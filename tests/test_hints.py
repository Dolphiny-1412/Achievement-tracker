from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest

from achievement_tracker import cli
from achievement_tracker.db import open_database
from achievement_tracker.hints import (
    HintError,
    UnknownAchievementError,
    export_hint_pack,
    get_achievement_hints,
    import_hint_pack,
    set_achievement_hint,
    set_achievement_spoiler_meta,
)
from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.registry import add_game
from achievement_tracker.server import make_server
from achievement_tracker.unlocks import evaluate_database, record_imported_achievements


def _seed_bloodborne(db_path: Path) -> tuple[int, int]:
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Bloodborne")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement(
                    key="trophy_010",
                    title="Cainhurst",
                    description="Gain admittance to Cainhurst, the lost and ruined castle.",
                    achieved=False,
                    platform="shadps4",
                    grade="silver",
                    is_hidden=True,
                ),
            ],
            source="emulator",
            origin="emulator",
            verification_level="connector_reported",
            adapter_id="shadps4",
        )
        aid = int(
            conn.execute(
                "SELECT id FROM achievements WHERE game_id = ? AND key = 'trophy_010'", (gid,)
            ).fetchone()[0]
        )
        return gid, aid
    finally:
        conn.close()


def test_progressive_spoiler_free_hint_tiers_never_leak_higher_tiers(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    _gid, aid = _seed_bloodborne(db_path)
    conn = open_database(db_path)
    try:
        set_achievement_spoiler_meta(
            conn, aid, missable=False, hint_tags=["exploration", "post_game_ok"]
        )
        set_achievement_hint(
            conn, aid, tier=1, hint_text="Optional exploration area; reachable from mid-game onward."
        )
        set_achievement_hint(
            conn, aid, tier=2, hint_text="Find a hidden back path from the woods to an early clinic."
        )
        set_achievement_hint(
            conn, aid, tier=3, hint_text="Pick up the Cainhurst Summons in Iosefka's Clinic and visit Hemwick."
        )

        # Tier 0 reveals metadata + available tiers ONLY, zero hint text
        v0 = get_achievement_hints(conn, aid, max_tier=0)
        assert v0.is_hidden is True
        assert v0.missable is False
        assert v0.hint_tags == ("exploration", "post_game_ok")
        assert v0.available_tiers == (1, 2, 3)
        assert v0.hints == ()

        # Tier 1 reveals ONLY the zero-spoiler nudge (never mentions Clinic or Summons)
        v1 = get_achievement_hints(conn, aid, max_tier=1)
        assert [h.tier for h in v1.hints] == [1]
        assert "Clinic" not in json.dumps(v1.to_dict())

        # Tier 2 reveals Tiers 1 and 2 only
        v2 = get_achievement_hints(conn, aid, max_tier=2)
        assert [h.tier for h in v2.hints] == [1, 2]
        assert "Summons" not in json.dumps(v2.to_dict())

        # Tier 3 reveals all 3
        v3 = get_achievement_hints(conn, aid, max_tier=3)
        assert [h.tier for h in v3.hints] == [1, 2, 3]
        assert "Summons" in v3.hints[2].text
    finally:
        conn.close()


def test_builtin_hints_for_tracker_auto_achievements(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Starfall Outpost")
        conn.execute(
            """
            INSERT INTO sessions (game_id, started_at, ended_at, end_reason, last_seen_at)
            VALUES (?, '2026-12-10T10:00:00.000Z', '2026-12-10T10:15:00.000Z', 'process_exit', '2026-12-10T10:15:00.000Z')
            """,
            (gid,),
        )
        evaluate_database(conn)
        row = conn.execute(
            "SELECT id FROM achievements WHERE game_id = ? AND source = 'tracker_auto' AND key = 'first_launch'",
            (gid,),
        ).fetchone()
        assert row is not None
        view = get_achievement_hints(conn, int(row["id"]), max_tier=2)
        assert view.available_tiers == (1, 2)
        assert len(view.hints) == 2
        assert all(h.source == "builtin" for h in view.hints)
    finally:
        conn.close()


def test_hint_pack_import_export_and_validation(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    gid, aid = _seed_bloodborne(db_path)
    conn = open_database(db_path)
    try:
        pack = {
            "schema_version": 1,
            "game": "Bloodborne",
            "achievements": [
                {
                    "key": "trophy_010",
                    "missable": False,
                    "tags": ["exploration", "post_game_ok"],
                    "hints": {
                        "1": "Optional area hidden behind an early-game detour.",
                        "2": "Look for a back cave in the Forbidden Woods.",
                    },
                },
                {
                    "key": "nonexistent_key",
                    "hints": {"1": "Ignored unmatched trophy."},
                },
            ],
        }
        summary = import_hint_pack(conn, pack)
        assert summary.achievements_matched == 1
        assert summary.achievements_unmatched == 1
        assert summary.hints_written == 2

        exported = export_hint_pack(conn, gid)
        assert exported["schema_version"] == 1
        assert exported["game"] == "Bloodborne"
        assert len(exported["achievements"]) == 1
        assert exported["achievements"][0]["hints"]["1"].startswith("Optional area")

        # Validation failures
        with pytest.raises(HintError):
            set_achievement_hint(conn, aid, tier=4, hint_text="invalid tier")
        with pytest.raises(HintError):
            set_achievement_spoiler_meta(conn, aid, hint_tags=["not_a_real_tag"])
        with pytest.raises(UnknownAchievementError):
            get_achievement_hints(conn, 999999, max_tier=1)
    finally:
        conn.close()


def test_hints_server_endpoints_and_cli(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "tracker.db"
    _gid, aid = _seed_bloodborne(db_path)

    # CLI set + show + export + import
    assert (
        cli.main(
            [
                "--db",
                str(db_path),
                "hints",
                "set",
                str(aid),
                "--tier",
                "1",
                "--text",
                "Zero-spoiler nudge.",
                "--tags",
                "exploration",
            ]
        )
        == 0
    )
    assert cli.main(["--db", str(db_path), "hints", "show", str(aid), "--tier", "1"]) == 0
    out = capsys.readouterr().out
    assert "Zero-spoiler nudge." in out

    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/csrf", headers={"Host": f"127.0.0.1:{port}"})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        # Add Tier 2 hint via CSRF-protected POST
        body = json.dumps(
            {
                "achievement_id": aid,
                "tier": 2,
                "hint_text": "Specific direction clue.",
                "missable": True,
                "tags": ["exploration"],
            }
        ).encode()
        c.request(
            "POST",
            "/api/actions/set-hint",
            body=body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(body)),
            },
        )
        post_resp = c.getresponse()
        assert post_resp.status == 200
        post_resp.read()

        # /api/achievements reports spoiler metadata + available tiers without leaking hint text
        c.request("GET", "/api/achievements", headers={"Host": f"127.0.0.1:{port}"})
        ach_payload = json.loads(c.getresponse().read())
        item = ach_payload["catalog"][0]
        assert item["is_hidden"] is True
        assert item["missable"] is True
        assert item["hint_tiers_available"] == [1, 2]
        assert "Specific direction clue." not in json.dumps(ach_payload)

        # GET /api/achievements/<id>/hints?max_tier=1 returns Tier 1 only!
        c.request(
            "GET", f"/api/achievements/{aid}/hints?max_tier=1", headers={"Host": f"127.0.0.1:{port}"}
        )
        h1 = json.loads(c.getresponse().read())
        assert h1["available_tiers"] == [1, 2]
        assert len(h1["hints"]) == 1
        assert h1["hints"][0]["tier"] == 1
        assert "Specific direction clue." not in json.dumps(h1)

        # GET /api/achievements/<id>/hints?max_tier=2 reveals Tier 2!
        c.request(
            "GET", f"/api/achievements/{aid}/hints?max_tier=2", headers={"Host": f"127.0.0.1:{port}"}
        )
        h2 = json.loads(c.getresponse().read())
        assert [x["tier"] for x in h2["hints"]] == [1, 2]
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)
