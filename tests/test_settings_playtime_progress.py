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


def test_achievement_groups_base_vs_dlc_dedup_and_api(tmp_path: Path, clock) -> None:
    """Base Game vs. DLC/Chapter groups inherit across PSN+Steam dedup and filter via /api/achievements."""
    from achievement_tracker.dedup import load_deduplicated_achievements

    db_path = tmp_path / "groups.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Bloodborne", clock=clock)
        # Import PSN catalog with 5 Base Game non-Plat trophies + Platinum + 2 DLC ("001" -> The Old Hunters)
        psn_items = [
            ImportedAchievement(
                key="psn_NPWR05818_00_0",
                title="Bloodborne",
                description="All trophies acquired. Hats off!",
                achieved=False,
                platform="psn",
                grade="platinum",
                group_id="default",
                group_name="Base Game",
                is_dlc=False,
                unlocked_at=None,
            ),
            ImportedAchievement("psn_NPWR05818_00_1", "Father Gascoigne", "Defeat Gascoigne.", True, clock(), platform="psn", grade="bronze", group_id="default", group_name="Base Game", is_dlc=False),
            ImportedAchievement("psn_NPWR05818_00_2", "Vicar Amelia", "Defeat Amelia.", True, clock(), platform="psn", grade="bronze", group_id="default", group_name="Base Game", is_dlc=False),
            ImportedAchievement("psn_NPWR05818_00_3", "Shadow of Yharnam", "Defeat Shadows.", True, clock(), platform="psn", grade="bronze", group_id="default", group_name="Base Game", is_dlc=False),
            ImportedAchievement("psn_NPWR05818_00_4", "Rom, the Vacuous Spider", "Defeat Rom.", True, clock(), platform="psn", grade="silver", group_id="default", group_name="Base Game", is_dlc=False),
            ImportedAchievement("psn_NPWR05818_00_5", "Yharnam, Pthumerian Queen", "Defeat Yharnam.", True, clock(), platform="psn", grade="gold", group_id="default", group_name="Base Game", is_dlc=False),
            ImportedAchievement(
                key="psn_NPWR05818_00_6",
                title="Ludwig, the Holy Blade",
                description="Defeat the beast that once was Ludwig, the Holy Blade.",
                achieved=False,
                platform="psn",
                grade="silver",
                group_id="001",
                group_name="Bloodborne: The Old Hunters",
                is_dlc=True,
                unlocked_at=None,
            ),
            ImportedAchievement(
                key="psn_NPWR05818_00_7",
                title="Orphan of Kos",
                description="Defeat Great One: Orphan of Kos.",
                achieved=False,
                platform="psn",
                grade="gold",
                group_id="001",
                group_name="Bloodborne: The Old Hunters",
                is_dlc=True,
                unlocked_at=None,
            ),
        ]
        record_imported_achievements(
            conn,
            game_id=gid,
            items=psn_items,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
            clock=clock,
        )
        # Also add a matching Steam achievement without group metadata to verify PSN inheritance
        steam_items = [
            ImportedAchievement(
                key="steam:999:LUDWIG",
                title="Ludwig, the Holy Blade",
                description="Defeat the beast that once was Ludwig, the Holy Blade.",
                achieved=True,
                platform="steam",
                unlocked_at=clock(),
            ),
        ]
        record_imported_achievements(
            conn,
            game_id=gid,
            items=steam_items,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
            clock=clock,
        )

        # Completing Base Game (all 5 non-plat base trophies unlocked) auto-unlocks Base Platinum
        # even while DLC trophy "Orphan of Kos" is still locked!
        unified = load_deduplicated_achievements(conn, game_id=gid)
        plat = next(u for u in unified if u["title"] == "Bloodborne")
        assert plat["unlocked"] is True

        ludwig = next(u for u in unified if u["title"] == "Ludwig, the Holy Blade")
        assert ludwig["is_dlc"] is True
        assert ludwig["group_id"] == "001"
        assert ludwig["group_name"] == "Bloodborne: The Old Hunters"
        assert ludwig["unlocked"] is True
        assert set(ludwig["platforms"]) == {"psn", "steam"}
    finally:
        conn.close()

    srv = make_server(db_path, port=0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        port = srv.server_address[1]

        def get_json(path: str):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                c.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
                r = c.getresponse()
                return r.status, json.loads(r.read().decode("utf-8"))
            finally:
                c.close()

        st, doc_all = get_json(f"/api/achievements?game_id={gid}&limit=50")
        assert st == 200
        assert len(doc_all["catalog"]) == 8
        assert len(doc_all["groups"]) == 2
        assert doc_all["groups"][0]["id"] == "default"
        assert doc_all["groups"][0]["is_dlc"] is False
        assert doc_all["groups"][0]["unlocked"] == 6
        assert doc_all["groups"][0]["total"] == 6
        assert doc_all["groups"][1]["id"] == "001"
        assert doc_all["groups"][1]["name"] == "Bloodborne: The Old Hunters"
        assert doc_all["groups"][1]["is_dlc"] is True
        assert doc_all["groups"][1]["unlocked"] == 1
        assert doc_all["groups"][1]["total"] == 2

        # Default order puts Base Game first (Platinum -> Base trophies), then DLC group
        assert doc_all["catalog"][0]["title"] == "Bloodborne"
        assert all(i["is_dlc"] is False for i in doc_all["catalog"][:6])
        assert all(i["is_dlc"] is True for i in doc_all["catalog"][6:])

        st, doc_base = get_json(f"/api/achievements?game_id={gid}&group=base")
        assert st == 200 and len(doc_base["catalog"]) == 6
        assert all(i["is_dlc"] is False for i in doc_base["catalog"])

        st, doc_dlc = get_json(f"/api/achievements?game_id={gid}&group=dlc")
        assert st == 200 and len(doc_dlc["catalog"]) == 2
        assert all(i["is_dlc"] is True for i in doc_dlc["catalog"])

        st, doc_g1 = get_json(f"/api/achievements?game_id={gid}&group=001")
        assert st == 200 and len(doc_g1["catalog"]) == 2
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_sync_psn_trophy_groups_for_database(tmp_path: Path, clock) -> None:
    """PSN trophyGroups backfill updates group_id, group_name, and is_dlc on existing rows."""
    from achievement_tracker.adapters.psn import sync_psn_trophy_groups_for_database

    db_path = tmp_path / "psn_groups.db"
    conn = open_database(db_path)
    try:
        set_plugin_enabled(tmp_path, "psn", True)
        gid = add_game(conn, "Zenless Zone Zero", clock=clock)
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("psn_NPWR41929_00_0", "Base Plat", None, False, platform="psn", grade="platinum"),
                ImportedAchievement("psn_NPWR41929_00_1", "Base One", None, False, platform="psn", grade="bronze"),
                ImportedAchievement("psn_NPWR41929_00_2", "Chapter Four Boss", None, False, platform="psn", grade="silver"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
            clock=clock,
        )

        class _FakePsnGroupTransport:
            def request(self, method, url, *, headers=None, body=None, follow_redirects=True, timeout=20.0):
                if "/oauth/authorize" in url:
                    return PsnHttpResponse(302, {"location": "com.scee.psxandroid.scecompcall://redirect?code=v3.abc"}, b"")
                if "/oauth/token" in url:
                    return PsnHttpResponse(200, {}, json.dumps({"access_token": "tok_test"}).encode("utf-8"))
                if "/trophyGroups" in url and "/trophies" not in url:
                    return PsnHttpResponse(
                        200,
                        {},
                        json.dumps({
                            "trophyGroups": [
                                {"trophyGroupId": "default", "trophyGroupName": "Zenless Zone Zero"},
                                {"trophyGroupId": "001", "trophyGroupName": "Tour de Inferno"},
                            ]
                        }).encode("utf-8"),
                    )
                if "/trophies" in url:
                    return PsnHttpResponse(
                        200,
                        {},
                        json.dumps({
                            "trophies": [
                                {"trophyId": 0, "trophyGroupId": "default", "trophyName": "Base Plat"},
                                {"trophyId": 1, "trophyGroupId": "default", "trophyName": "Base One"},
                                {"trophyId": 2, "trophyGroupId": "001", "trophyName": "Chapter Four Boss"},
                            ]
                        }).encode("utf-8"),
                    )
                return PsnHttpResponse(404, {}, b"{}")

        games_updated, rows_updated = sync_psn_trophy_groups_for_database(
            conn,
            npsso="n" * 64,
            data_dir=tmp_path,
            transport=_FakePsnGroupTransport(),
        )
        assert games_updated == 1
        assert rows_updated == 3

        rows = {
            r["key"]: (r["group_id"], r["group_name"], int(r["is_dlc"]))
            for r in conn.execute("SELECT key, group_id, group_name, is_dlc FROM achievements").fetchall()
        }
        assert rows["psn_NPWR41929_00_0"] == ("default", "Base Game", 0)
        assert rows["psn_NPWR41929_00_1"] == ("default", "Base Game", 0)
        assert rows["psn_NPWR41929_00_2"] == ("001", "Tour de Inferno", 1)
    finally:
        conn.close()


def test_save_file_playtime_seeds_counter_and_never_goes_down(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from achievement_tracker.playtime import (
        extract_playtime_from_save_file,
        sync_save_playtime,
    )
    from achievement_tracker.registry import add_executable
    from achievement_tracker.server import build_summary

    # 1. Self-describing JSON, INI, XML (Stardew millisecondsPlayed), and HH:MM:SS formats
    f_json = tmp_path / "slot0.json"
    f_json.write_text(json.dumps({"profile": {"playTime": 36000}}), encoding="utf-8")
    assert extract_playtime_from_save_file(f_json) == 36000.0

    f_xml = tmp_path / "SaveGameInfo"
    f_xml.write_text("<Farmer><millisecondsPlayed>7200000</millisecondsPlayed></Farmer>", encoding="utf-8")
    assert extract_playtime_from_save_file(f_xml) == 7200.0

    f_ini = tmp_path / "save.ini"
    f_ini.write_text("[Save]\nTotalPlayTime=12:30:00\n", encoding="utf-8")
    assert extract_playtime_from_save_file(f_ini) == 12.5 * 3600.0

    # Reject absurd Unix timestamps so timestamps are never mistaken for playtime
    f_ts = tmp_path / "bad.json"
    f_ts.write_text(json.dumps({"playtime": 1700000000}), encoding="utf-8")
    assert extract_playtime_from_save_file(f_ts) is None

    # 2. End-to-end monotonic counter: starts at save file (10h), ticks up with live session (+30m = 10.5h),
    #    and NEVER goes down even if the save file is reset to 1h or deleted!
    save_root = tmp_path / "AppData"
    g_save_dir = save_root / "MomoGames" / "FlipWitch"
    g_save_dir.mkdir(parents=True)
    save_file = g_save_dir / "player_0.fun"
    save_file.write_text(json.dumps({"playtime_seconds": 36000}), encoding="utf-8")  # 10h 00m

    db_path = tmp_path / "save_pt.db"
    conn = open_database(db_path)
    try:
        t0 = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc)
        gid = add_game(conn, "FlipWitch", clock=lambda: t0)
        add_executable(conn, gid, process_name="FlipWitch.exe", clock=lambda: t0)

        # Initial save sync at 10:00 -> counter starts at 10h (36000s)
        res1 = sync_save_playtime(conn, search_roots=[save_root], clock=lambda: t0)
        assert res1.games_updated == 1
        s1 = build_summary(conn, clock=lambda: t0)
        assert s1["games"][0]["playtime_seconds"] == 36000.0

        # Player plays a 30-minute session AFTER 10:00 (10:10 -> 10:40) -> counter ticks UP to 10h 30m (37800s)!
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, ended_at, last_seen_at, end_reason) "
            "VALUES (?, '2026-06-10T10:10:00.000Z', '2026-06-10T10:40:00.000Z', '2026-06-10T10:40:00.000Z', 'process_exit')",
            (gid,),
        )
        conn.commit()
        t1 = datetime(2026, 6, 10, 11, 0, 0, tzinfo=timezone.utc)
        s2 = build_summary(conn, clock=lambda: t1)
        assert s2["games"][0]["playtime_seconds"] == 37800.0

        # Save file gets reset to 1h (3600s) — re-sync MUST NOT lower counter!
        save_file.write_text(json.dumps({"playtime_seconds": 3600}), encoding="utf-8")
        res2 = sync_save_playtime(conn, search_roots=[save_root], clock=lambda: t1)
        assert res2.games_updated == 0
        s3 = build_summary(conn, clock=lambda: t1)
        assert s3["games"][0]["playtime_seconds"] == 37800.0

        # Save file increases to 15h (54000s) after offline play -> counter smoothly rises to 15h!
        save_file.write_text(json.dumps({"playtime_seconds": 54000}), encoding="utf-8")
        t2 = datetime(2026, 6, 10, 18, 0, 0, tzinfo=timezone.utc)
        res3 = sync_save_playtime(conn, search_roots=[save_root], clock=lambda: t2)
        assert res3.games_updated == 1
        s4 = build_summary(conn, clock=lambda: t2)
        assert s4["games"][0]["playtime_seconds"] == 54000.0
    finally:
        conn.close()

