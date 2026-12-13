from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from achievement_tracker.connector import make_connector_server
from achievement_tracker.registry import add_executable, add_game
from achievement_tracker.unlocks import (
    CONNECTOR_ORIGIN,
    CONNECTOR_SOURCE,
    CONNECTOR_VERIFICATION_LEVEL,
    list_unlocks,
)
from achievement_tracker.verification import (
    MAX_LINE_BYTES,
    VerificationError,
    verify_connector_message,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def connector_server(conn: sqlite3.Connection, db_path: Path, clock):
    gid = add_game(conn, "Test Game", clock=clock)
    add_executable(conn, gid, process_name="test_game.exe", clock=clock)
    srv = make_connector_server(db_path, port=0, clock=clock)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv, gid
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def send_raw_bytes(port: int, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.settimeout(5)
        sock.sendall(data)
        reader = sock.makefile("rb")
        try:
            return reader.readline()
        finally:
            reader.close()


# -- Operation (c): pure verification tests -----------------------------------


def test_verify_drops_token_from_verified_event() -> None:
    token = "super-secret-session-token"
    raw = json.dumps(
        {
            "protocol_version": 1,
            "token": token,
            "connector_id": "mod-a",
            "event_type": "custom_event",
            "game": "Test Game",
            "idempotency_key": "k1",
            "payload": {"score": 10},
        }
    )
    ev = verify_connector_message(raw, expected_token=token)
    assert ev.connector_id == "mod-a"
    assert ev.payload == {"score": 10}
    assert token not in repr(ev)


@pytest.mark.parametrize(
    "msg,expected_code",
    [
        ("not json", "invalid"),
        ("[]", "invalid"),
        (json.dumps({"protocol_version": 2, "token": "tok", "connector_id": "c", "event_type": "ping"}), "invalid"),
        (json.dumps({"protocol_version": True, "token": "tok", "connector_id": "c", "event_type": "ping"}), "invalid"),
        (json.dumps({"protocol_version": 1, "token": "wrong", "connector_id": "c", "event_type": "ping"}), "unauthorized"),
        (json.dumps({"protocol_version": 1, "connector_id": "c", "event_type": "ping"}), "unauthorized"),
        (json.dumps({"protocol_version": 1, "token": "tok", "connector_id": "c", "event_type": "bogus"}), "invalid"),
        (json.dumps({"protocol_version": 1, "token": "tok", "connector_id": "c", "event_type": "ping", "extra": 1}), "invalid"),
        (json.dumps({"protocol_version": 1, "token": "tok", "connector_id": "bad\x00id", "event_type": "ping"}), "invalid"),
        (json.dumps({"protocol_version": 1, "token": "tok", "connector_id": "c", "event_type": "custom_event", "game": "G"}), "invalid"),
        (json.dumps({"protocol_version": 1, "token": "tok", "connector_id": "c", "event_type": "achievement_unlock", "game": "G", "idempotency_key": "k1"}), "invalid"),
        (
            json.dumps(
                {
                    "protocol_version": 1,
                    "token": "tok",
                    "connector_id": "c",
                    "event_type": "custom_event",
                    "game": "G",
                    "idempotency_key": "k1",
                    "occurred_at": "2026-01-01 12:00:00",  # missing Z
                }
            ),
            "invalid",
        ),
        (
            json.dumps(
                {
                    "protocol_version": 1,
                    "token": "tok",
                    "connector_id": "c",
                    "event_type": "custom_event",
                    "game": "G",
                    "idempotency_key": "k1",
                    "payload": {"a": {"b": {"c": {"d": {"e": 1}}}}},  # too deep
                }
            ),
            "invalid",
        ),
    ],
)
def test_verify_rejects_bad_messages(msg: str, expected_code: str) -> None:
    with pytest.raises(VerificationError) as exc_info:
        verify_connector_message(msg, expected_token="tok")
    assert exc_info.value.code == expected_code


# -- Threat-model & transport security tests ----------------------------------


def test_refuses_non_loopback_bind(db_path: Path) -> None:
    with pytest.raises(ValueError):
        make_connector_server(db_path, host="0.0.0.0", port=0)


def test_wrong_token_rejected_and_writes_nothing(connector_server, conn: sqlite3.Connection) -> None:
    srv, _ = connector_server
    port = srv.server_address[1]
    line = (
        json.dumps(
            {
                "protocol_version": 1,
                "token": "0" * 64,
                "connector_id": "evil",
                "event_type": "achievement_unlock",
                "game": "Test Game",
                "idempotency_key": "spoof-1",
                "achievement_key": "free_win",
                "title": "Free Win",
            }
        )
        + "\n"
    ).encode("utf-8")
    reply = json.loads(send_raw_bytes(port, line))
    assert reply["ok"] is False
    assert reply["status"] == "unauthorized"
    assert conn.execute("SELECT count(*) FROM achievement_events").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM achievement_unlocks").fetchone()[0] == 0


def test_browser_http_request_rejected_immediately(connector_server, conn: sqlite3.Connection) -> None:
    srv, _ = connector_server
    port = srv.server_address[1]
    reply = json.loads(send_raw_bytes(port, b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"))
    assert reply["ok"] is False
    assert reply["status"] == "invalid"
    assert conn.execute("SELECT count(*) FROM achievement_events").fetchone()[0] == 0


def test_oversized_line_rejected_without_crashing_server(connector_server) -> None:
    srv, _ = connector_server
    port = srv.server_address[1]
    huge = b"{" + (b"a" * (MAX_LINE_BYTES + 100)) + b"}\n"
    reply = json.loads(send_raw_bytes(port, huge))
    assert reply["ok"] is False
    assert reply["status"] == "invalid"
    # Server is still healthy for a valid ping afterward
    ping = (
        json.dumps({"protocol_version": 1, "token": srv.token, "connector_id": "ok", "event_type": "ping"}) + "\n"
    ).encode("utf-8")
    assert json.loads(send_raw_bytes(port, ping))["ok"] is True


def test_unknown_game_rejected_cleanly(connector_server, conn: sqlite3.Connection) -> None:
    srv, _ = connector_server
    port = srv.server_address[1]
    line = (
        json.dumps(
            {
                "protocol_version": 1,
                "token": srv.token,
                "connector_id": "mod",
                "event_type": "custom_event",
                "game": "Unregistered Game",
                "idempotency_key": "e1",
            }
        )
        + "\n"
    ).encode("utf-8")
    reply = json.loads(send_raw_bytes(port, line))
    assert reply["ok"] is False
    assert reply["status"] == "unknown_game"
    assert conn.execute("SELECT count(*) FROM achievement_events").fetchone()[0] == 0


# -- Recording, provenance, idempotency & fake test game end-to-end -----------


def test_fake_test_game_end_to_end_and_provenance(
    connector_server, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    srv, gid = connector_server
    handshake = srv.write_handshake_file(tmp_path / "connector.session.json")

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "fixtures" / "test_game.py"),
            "--handshake-file",
            str(handshake),
            "--auto",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    replies = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert len(replies) == 5
    # 1. ping
    assert replies[0] == {"ok": True, "status": "ok", "connector_id": "test-game-v1"}
    # 2. custom_event (event recorded, no unlock)
    assert replies[1]["status"] == "accepted" and replies[1]["created"] is True and replies[1]["unlocked"] is False
    # 3. first_coin unlock
    assert replies[2]["status"] == "accepted" and replies[2]["created"] is True and replies[2]["unlocked"] is True
    # 4. duplicate first_coin retry -> idempotent!
    assert replies[3]["status"] == "duplicate" and replies[3]["created"] is False and replies[3]["unlocked"] is False
    assert replies[3]["event_id"] == replies[2]["event_id"]
    # 5. boss_slime unlock
    assert replies[4]["status"] == "accepted" and replies[4]["unlocked"] is True

    # Verify DB rows & strict provenance (and zero token leakage in DB!)
    assert conn.execute("SELECT count(*) FROM achievement_events").fetchone()[0] == 3
    payloads = [r[0] for r in conn.execute("SELECT payload FROM achievement_events")]
    assert all(srv.token not in p for p in payloads)

    unlocks = list_unlocks(conn, game_id=gid)
    assert {u.key for u in unlocks} == {"first_coin", "boss_slime"}
    for u in unlocks:
        assert u.source == CONNECTOR_SOURCE == "game_connector"
        assert u.verification_level == CONNECTOR_VERIFICATION_LEVEL == "connector_reported"
        assert u.origin == CONNECTOR_ORIGIN == "connector"
        assert u.event_id is not None


def test_second_event_for_same_achievement_does_not_duplicate_unlock(
    connector_server, conn: sqlite3.Connection
) -> None:
    srv, gid = connector_server
    port = srv.server_address[1]
    for key in ("evt-1", "evt-2"):
        msg = (
            json.dumps(
                {
                    "protocol_version": 1,
                    "token": srv.token,
                    "connector_id": "mod",
                    "event_type": "achievement_unlock",
                    "game": "Test Game",
                    "idempotency_key": key,
                    "achievement_key": "first_coin",
                    "title": "First Coin",
                }
            )
            + "\n"
        ).encode("utf-8")
        resp = json.loads(send_raw_bytes(port, msg))
        assert resp["ok"] is True
        assert resp["unlocked"] is (key == "evt-1")

    assert conn.execute("SELECT count(*) FROM achievement_events").fetchone()[0] == 2
    assert len(list_unlocks(conn, game_id=gid)) == 1
