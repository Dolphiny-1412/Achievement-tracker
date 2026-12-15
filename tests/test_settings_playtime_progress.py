from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from achievement_tracker.adapters.psn import PsnHttpResponse
from achievement_tracker.db import open_database
from achievement_tracker.playtime import (
    combine_game_playtime,
    parse_iso8601_duration,
    set_game_platform_playtime,
    sync_psn_playtime,
    sync_steam_playtime,
)
from achievement_tracker.plugins import ImportedAchievement, set_plugin_enabled
from achievement_tracker.registry import add_game, set_external_id
from achievement_tracker.server import build_achievements, build_summary, make_server
from achievement_tracker.settings import load_user_settings, save_user_settings
from achievement_tracker.unlocks import record_imported_achievements


def test_parse_iso8601_duration_and_combine_playtime() -> None:
    assert parse_iso8601_duration("PT648H3M40S") == pytest.approx(648 * 3600 + 3 * 60 + 40)
    assert parse_iso8601_duration("P2DT4H") == pytest.approx(2 * 86400 + 4 * 3600)
    assert parse_iso8601_duration("invalid") == 0.0

    # Fortnite: Epic 100h + PSN 500h + local PC 5h -> max(5h, 100h) + 500h = 600h (no double-counting PC!)
    total, bd = combine_game_playtime(5 * 3600, {"epic": 100 * 3600, "psn": 500 * 3600}, combine=True)
    assert total == pytest.approx(600 * 3600)
    assert bd["epic"] == 100 * 3600 and bd["psn"] == 500 * 3600

    # When combine=False, returns only local PC sessions
    local_only, _ = combine_game_playtime(5 * 3600, {"epic": 100 * 3600, "psn": 500 * 3600}, combine=False)
    assert local_only == pytest.approx(5 * 3600)


def test_sync_psn_and_local_steam_playtime(conn, tmp_path: Path, clock) -> None:
    gid_fn = add_game(conn, "Fortnite", clock=clock)
    gid_lc = add_game(conn, "Lethal Company", clock=clock)
    set_external_id(conn, gid_lc, "steam", "1966720", clock=clock)

    # Mock local Steam localconfig.vdf with 120 minutes (2h) for Lethal Company
    steam_root = tmp_path / "Steam"
    cfg_dir = steam_root / "userdata" / "12345" / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "localconfig.vdf").write_text(
        '"UserLocalConfigStore"\n{\n  "Software"\n  {\n    "Valve"\n    {\n      "Steam"\n      {\n        "apps"\n        {\n          "1966720"\n          {\n            "Playtime" "120"\n          }\n        }\n      }\n    }\n  }\n}\n',
        encoding="utf-8",
    )
    st_res = sync_steam_playtime(conn, steam_root=steam_root, clock=clock)
    assert st_res.games_updated == 1
    assert st_res.total_hours_synced == pytest.approx(2.0)

    # Mock PSN Game List v2 returning Fortnite PS5 (600h) + PS4 (100h) + YouTube media app (ignored)
    set_plugin_enabled(tmp_path, "psn", True)

    class FakePsnPlaytimeTransport:
        def request(self, method, url, *, headers=None, body=None, follow_redirects=True, timeout=20.0):
            if "/oauth/authorize" in url:
                return PsnHttpResponse(302, {"location": "com.scee.psxandroid.scecompcall://redirect?code=v3.PT"}, b"")
            if "/oauth/token" in url:
                return PsnHttpResponse(200, {}, json.dumps({"access_token": "tok-pt"}).encode("utf-8"))
            if "/gamelist/v2/" in url:
                return PsnHttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "titles": [
                                {"name": "Fortnite", "category": "ps5_native_game", "playDuration": "PT600H0M0S"},
                                {"name": "Fortnite", "category": "ps4_game", "playDuration": "PT100H0M0S"},
                                {"name": "YouTube", "category": "media_app", "playDuration": "PT25H0M0S"},
                            ],
                            "nextOffset": None,
                        }
                    ).encode("utf-8"),
                )
            return PsnHttpResponse(404, {}, b"{}")

    ps_res = sync_psn_playtime(conn, npsso="n" * 64, data_dir=tmp_path, transport=FakePsnPlaytimeTransport(), clock=clock)
    assert ps_res.games_updated == 1
    assert ps_res.total_hours_synced == pytest.approx(700.0)

    # Add manual Epic playtime (50h) for Fortnite -> combined Fortnite = 750h!
    set_game_platform_playtime(conn, gid_fn, "epic", 50 * 3600, clock=clock)
    summary = build_summary(conn, clock=clock)
    by_id = {g["id"]: g for g in summary["games"]}
    assert by_id[gid_fn]["playtime_seconds"] == pytest.approx(750 * 3600)
    assert by_id[gid_lc]["playtime_seconds"] == pytest.approx(2 * 3600)


def test_user_settings_and_achievement_progress_bars(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "VALORANT")
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement(
                "hs300",
                "Right between the eyes.",
                "Get 300 Headshots",
                False,
                platform="psn",
                grade="silver",
                progress_current=60,
                progress_target=300,
                progress_unit="headshots",
            ),
            ImportedAchievement("kill1", "Who's next?", "Get 1 Kill", True, platform="psn", grade="bronze"),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="psn",
    )
    ach = build_achievements(conn, game_id=gid)["catalog"]
    by_t = {a["title"]: a for a in ach}
    assert by_t["Right between the eyes."]["progress_has_counter"] is True
    assert by_t["Right between the eyes."]["progress_fraction"] == pytest.approx(0.2)
    assert by_t["Right between the eyes."]["progress_current"] == 60.0
    assert by_t["Right between the eyes."]["progress_target"] == 300.0
    assert by_t["Who's next?"]["progress_fraction"] == 1.0
    conn.close()

    # Settings persistence + server API
    assert load_user_settings(tmp_path).keep_revealed_spoilers is True
    saved = save_user_settings(
        tmp_path,
        {"profile_name": "Dolph", "keep_revealed_spoilers": False, "date_format": "yyyy-mm-dd"},
    )
    assert saved.profile_name == "Dolph"
    assert saved.keep_revealed_spoilers is False
    assert saved.date_format == "yyyy-mm-dd"

    srv = make_server(db_path, port=0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        port = srv.server_address[1]

        def req(method: str, path: str, payload: dict | None = None, token: str | None = None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                body = json.dumps(payload).encode("utf-8") if payload is not None else b""
                headers = {"Host": f"127.0.0.1:{port}"}
                if payload is not None:
                    headers["Content-Type"] = "application/json"
                    headers["Content-Length"] = str(len(body))
                if token:
                    headers["X-CSRF-Token"] = token
                c.request(method, path, body=body if payload is not None else None, headers=headers)
                r = c.getresponse()
                return r.status, json.loads(r.read().decode("utf-8"))
            finally:
                c.close()

        st, sdoc = req("GET", "/api/settings")
        assert st == 200 and sdoc["keep_revealed_spoilers"] is False

        _, csrf = req("GET", "/api/csrf")
        tok = csrf["csrf_token"]

        st, pdoc = req(
            "POST",
            "/api/actions/save-settings",
            {"keep_revealed_spoilers": True, "sound_enabled": False},
            token=tok,
        )
        assert st == 200
        assert pdoc["settings"]["keep_revealed_spoilers"] is True
        assert pdoc["settings"]["sound_enabled"] is False

        st_bad, _ = req("POST", "/api/actions/save-settings", {"date_format": "invalid"}, token=tok)
        assert st_bad == 400
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
