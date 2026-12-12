from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from achievement_tracker.processes import FakeProcessProvider, ProcessInfo
from achievement_tracker.registry import add_executable, add_game
from achievement_tracker.server import UI_DIR, make_server
from achievement_tracker.sessions import SessionTracker


@pytest.fixture
def server(conn, db_path: Path, clock):
    srv = make_server(db_path, port=0, clock=clock)  # port 0: pick a free port
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def request(srv, method: str = "GET", path: str = "/", host: str | None = None):
    port = srv.server_address[1]
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.putrequest(method, path, skip_host=True)
        client.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        client.endheaders()
        resp = client.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        client.close()


def test_index_served_with_strict_csp(server) -> None:
    status, headers, body = request(server)
    assert status == 200
    assert b"Achievement Tracker" in body
    csp = headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_localhost_host_header_accepted(server) -> None:
    status, _, _ = request(server, host=f"localhost:{server.server_address[1]}")
    assert status == 200


@pytest.mark.parametrize("host", ["evil.example:8765", "", "127.0.0.1", "127.0.0.1:1"])
def test_foreign_host_header_rejected(server, host: str) -> None:
    status, _, _ = request(server, host=host)
    assert status == 403


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_state_changing_methods_rejected(server, method: str) -> None:
    status, headers, _ = request(server, method=method, path="/api/summary")
    assert status == 405
    assert headers["Allow"] == "GET"


def test_unknown_path_404_and_no_traversal(server) -> None:
    assert request(server, path="/nope")[0] == 404
    assert request(server, path="/../pyproject.toml")[0] == 404
    assert request(server, path="/ui/../server.py")[0] == 404


def test_refuses_non_loopback_bind(db_path: Path) -> None:
    with pytest.raises(ValueError):
        make_server(db_path, host="0.0.0.0", port=0)


def test_summary_shows_playing_now(server, conn, clock) -> None:
    game = add_game(conn, "Lethal Company", clock=clock)
    add_executable(conn, game, process_name="Lethal Company.exe", clock=clock)
    provider = FakeProcessProvider([ProcessInfo(1, "Lethal Company.exe", None, 1.0)])
    tracker = SessionTracker(conn, provider, clock=clock)
    tracker.poll()
    clock.advance(120)
    tracker.poll()

    status, headers, body = request(server, path="/api/summary")
    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    data = json.loads(body)
    assert data["playing_now"][0]["name"] == "Lethal Company"
    assert data["games"][0]["playtime_seconds"] == pytest.approx(120)
    assert data["total_playtime_seconds"] == pytest.approx(120)


def test_stale_open_session_not_shown_as_playing(server, conn, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, process_name="g.exe", clock=clock)
    SessionTracker(conn, FakeProcessProvider([ProcessInfo(1, "g.exe", None, 1.0)]), clock=clock).poll()
    clock.advance(3600)  # monitor stopped an hour ago
    data = json.loads(request(server, path="/api/summary")[2])
    assert data["playing_now"] == []
    assert data["games"][0]["open_session_stale"] is True


def test_sessions_endpoint_and_param_validation(server, conn, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, process_name="g.exe", clock=clock)
    provider = FakeProcessProvider([ProcessInfo(1, "g.exe", None, 1.0)])
    tracker = SessionTracker(conn, provider, clock=clock, end_grace_seconds=0)
    tracker.poll()
    clock.advance(60)
    tracker.poll()
    provider.processes = []
    clock.advance(1)
    tracker.poll()

    status, _, body = request(server, path="/api/sessions?days=14")
    assert status == 200
    sessions = json.loads(body)["sessions"]
    assert sessions[0]["end_reason"] == "process_exit"
    assert sessions[0]["duration_seconds"] == pytest.approx(60)
    assert request(server, path="/api/sessions?days=abc")[0] == 400
    assert request(server, path="/api/sessions?days=0")[0] == 400


def test_ui_makes_no_external_requests() -> None:
    for path in UI_DIR.iterdir():
        text = path.read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text, path.name
        assert "innerHTML" not in text, path.name


def test_index_has_no_inline_script_or_style() -> None:
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    assert "<script>" not in html
    assert "style=" not in html
