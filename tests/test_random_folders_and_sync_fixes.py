"""Regression tests for randomly named game folders, Steam privacy/multi-account sync, and save-file unlock parsing."""

from __future__ import annotations

import json
import struct
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import pytest

from achievement_tracker.adapters import PrivacyBlockedError
from achievement_tracker.adapters.steam import ensure_owned_steam_games_registered
from achievement_tracker.db import open_database
from achievement_tracker.dedup import deduplicate_catalog_rows
from achievement_tracker.discovery import (
    looks_like_random_or_generic_folder,
    resolve_title,
    scan_folder,
)
from achievement_tracker.plugins import ImportedAchievement, set_plugin_enabled
from achievement_tracker.registry import add_game, set_external_id
from achievement_tracker.server import make_server
from achievement_tracker.steam_local import read_local_steam_achievements
from achievement_tracker.unlocks import record_imported_achievements
from achievement_tracker.watchers import (
    FileWatchSpec,
    evaluate_file_watch_spec,
    scan_device_achievement_files,
    sync_file_watch_spec,
)


def _touch(path: Path, size: int = 100) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"0" * size)
    return path


def _vdf_str(key: str, val: str) -> bytes:
    return b"\x01" + key.encode("utf-8") + b"\x00" + val.encode("utf-8") + b"\x00"


def _vdf_int(key: str, val: int) -> bytes:
    return b"\x02" + key.encode("utf-8") + b"\x00" + struct.pack("<i", val)


def _vdf_uint(key: str, val: int) -> bytes:
    return b"\x04" + key.encode("utf-8") + b"\x00" + struct.pack("<I", val)


def _vdf_map(key: str, body: bytes) -> bytes:
    return b"\x00" + key.encode("utf-8") + b"\x00" + body + b"\x08"


def _build_steam_bins(stats_dir: Path, app_id: str, acct_id: str, mask: int, unlock_ts: int) -> None:
    stats_dir.mkdir(parents=True, exist_ok=True)
    bit0 = _vdf_map(
        "0",
        _vdf_str("name", "ACH_FIRST_BOSS")
        + _vdf_map("display", _vdf_map("name", _vdf_str("english", "First Boss"))),
    )
    stat0 = _vdf_map("1", _vdf_str("type", "ACHIEVEMENTS") + _vdf_map("bits", bit0))
    schema = _vdf_map(app_id, _vdf_str("gamename", "Hollow Knight") + _vdf_map("stats", stat0)) + b"\x08"
    (stats_dir / f"UserGameStatsSchema_{app_id}.bin").write_bytes(schema)

    times_body = _vdf_uint("0", unlock_ts) if mask else b""
    user_entry = _vdf_int("data", mask) + (_vdf_map("AchievementTimes", times_body) if times_body else b"")
    user_bin = _vdf_map("cache", _vdf_map("1", user_entry)) + b"\x08"
    (stats_dir / f"UserGameStats_{acct_id}_{app_id}.bin").write_bytes(user_bin)


# -- Issue #1: Randomly named game folders ------------------------------------


def test_random_or_generic_folder_detector() -> None:
    for bad in ("New folder", "New folder (2)", "idk", "maybe", "xyz123", "a8f9c2d1", "zxqwpk", "12345"):
        assert looks_like_random_or_generic_folder(bad), bad
    for good in ("Hollow Knight", "Elden Ring", "R.E.P.O", "Cuphead", "Portal 2", "Cyberpunk 2077"):
        assert not looks_like_random_or_generic_folder(good), good


def test_scan_folder_resolves_random_folders_via_unity_pe_and_exe(tmp_path: Path) -> None:
    root = tmp_path / "Games"
    # 1. Unity *_Data inside random folder
    _touch(root / "xyz123" / "Hollow Knight.exe", size=1000)
    (root / "xyz123" / "Hollow Knight_Data").mkdir(parents=True)
    # 2. PE ProductName inside "New folder (2)" (jammed CamelCase humanized)
    pe_exe = _touch(root / "New folder (2)" / "game.exe", size=1000)
    # 3. Clean .exe name inside hex-gibberish folder
    _touch(root / "a8f9c2d1" / "Celeste.exe", size=1000)

    def fake_pe(p: Path) -> dict[str, str]:
        if p == pe_exe:
            return {"ProductName": "EldenRing"}
        return {}

    res = scan_folder(root, pe_reader=fake_pe)
    titles = {g.title for g in res.games}
    assert "Hollow Knight" in titles
    assert "Elden Ring" in titles
    assert "Celeste" in titles
    assert not ({"xyz123", "New folder (2)", "a8f9c2d1"} & titles)


def test_scan_folder_recurses_random_category_and_unwraps_wrapper(tmp_path: Path) -> None:
    root = tmp_path / "Games"
    # Random category folder holding 2 distinct games
    _touch(root / "idk" / "Hollow Knight" / "Hollow Knight.exe", size=1000)
    _touch(root / "idk" / "Celeste" / "Celeste.exe", size=1000)
    # Single-game random zip wrapper folder
    _touch(root / "asdf_99" / "Cuphead" / "Cuphead.exe", size=1000)

    res = scan_folder(root, pe_reader=lambda _: {})
    titles = {g.title for g in res.games}
    assert titles == {"Hollow Knight", "Celeste", "Cuphead"}


def test_real_folder_names_never_overridden_by_unity_slug_or_windowsnoeditor(tmp_path: Path) -> None:
    root = tmp_path / "Games"
    # Real folder "Welcome to the Game II" with internal Unity slug "WTTG2_Data"
    _touch(root / "Welcome to the Game II" / "WTTG2.exe", size=1000)
    (root / "Welcome to the Game II" / "WTTG2_Data").mkdir(parents=True)
    # Real folder "Tattletail" with "tattletail Windows_Data"
    _touch(root / "Tattletail" / "tattletail Windows.exe", size=1000)
    (root / "Tattletail" / "tattletail Windows_Data").mkdir(parents=True)
    # Unreal game with "WindowsNoEditor" inner folder
    _touch(root / "The Joy of Creation Reborn" / "WindowsNoEditor" / "TJOC.exe", size=1000)

    res = scan_folder(root, pe_reader=lambda _: {})
    titles = {g.title for g in res.games}
    assert titles == {"Welcome to the Game II", "Tattletail", "The Joy of Creation Reborn"}


def test_resolve_title_reads_local_steam_acf_for_random_folder(tmp_path: Path) -> None:
    steam = tmp_path / "Steam"
    (steam / "steamapps").mkdir(parents=True)
    (steam / "steamapps" / "appmanifest_367520.acf").write_text(
        '"AppState" { "appid" "367520" "name" "Hollow Knight" "installdir" "Hollow Knight" }',
        encoding="utf-8",
    )
    exe = _touch(tmp_path / "random_xyz" / "game.exe")
    title, src = resolve_title(
        exe,
        top_folder_name="random_xyz",
        steam_appid="367520",
        steam_root=steam,
        pe_reader=lambda _: {},
    )
    assert title == "Hollow Knight"
    assert src == "steam_local"


# -- Issue #2: Save-file parsers, dedup key matching, and Steam sync ----------


def test_json_map_unlocks_from_timestamp_only_and_extended_flags() -> None:
    payload = json.dumps(
        {
            "ACH_TIME_ONLY": {"earned_time": 1712345678},
            "ACH_HAVE": {"HaveAchieved": 1, "UnlockTime": 1712345700},
            "ACH_IS_UNL": {"is_unlocked": "true"},
            "ACH_PROG_DONE": {"cur_progress": 10, "max_progress": 10},
            "ACH_LOCKED": {"earned": False, "earned_time": 0},
        }
    ).encode("utf-8")
    spec = FileWatchSpec(id="t_json", game="Test", file_path=Path("achievements.json"), format="json_map")
    items = {it.key: it for it in evaluate_file_watch_spec(spec, payload)}
    assert items["ACH_TIME_ONLY"].achieved is True
    assert items["ACH_TIME_ONLY"].unlocked_at is not None
    assert items["ACH_HAVE"].achieved is True
    assert items["ACH_IS_UNL"].achieved is True
    assert items["ACH_PROG_DONE"].achieved is True
    assert items["ACH_LOCKED"].achieved is False


def test_json_map_ignores_static_schema_only_achievement_lists() -> None:
    schema_only = json.dumps(
        [
            {"name": "ACH_1", "displayName": "First Boss", "icon": "img/1.jpg", "icongray": "img/1g.jpg", "hidden": 0},
            {"name": "ACH_2", "displayName": "Second Boss", "icon": "img/2.jpg", "icongray": "img/2g.jpg", "hidden": 1},
        ]
    ).encode("utf-8")
    spec = FileWatchSpec(id="t_schema", game="Test", file_path=Path("achievements.json"), format="json_map")
    assert evaluate_file_watch_spec(spec, schema_only) == []


def test_ini_map_handles_utf16le_duplicates_and_time_only() -> None:
    ini_text = (
        "[ACH_DUP]\n"
        "HaveAchieved = 1\n"
        "UnlockTime = 1712345678\n\n"
        "[ACH_DUP]\n"
        "HaveAchieved = 1\n\n"
        "[ACH_TIME_ONLY]\n"
        "EarnedTime = 1712345800\n"
    )
    utf16_bytes = ini_text.encode("utf-16")
    spec = FileWatchSpec(id="t_ini", game="Test", file_path=Path("achievements.ini"), format="ini_map")
    items = {it.key: it for it in evaluate_file_watch_spec(spec, utf16_bytes)}
    assert items["ACH_DUP"].achieved is True
    assert items["ACH_TIME_ONLY"].achieved is True
    assert items["ACH_TIME_ONLY"].unlocked_at is not None


def test_save_file_normalized_key_unlocks_steam_catalog_card(tmp_path: Path) -> None:
    conn = open_database(tmp_path / "tracker.db")
    gid = add_game(conn, "Hollow Knight")
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement(
                key="ACH_FIRST_BOSS",
                title="First Boss",
                description="Defeat the first boss",
                achieved=False,
                platform="steam",
            )
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
    )
    ach_file = tmp_path / "achievements.json"
    ach_file.write_text(json.dumps({"ach-first-boss": {"earned_time": 1712345678}}), encoding="utf-8")
    spec = FileWatchSpec(id="hk_local", game="Hollow Knight", file_path=ach_file, format="json_map")
    synced = sync_file_watch_spec(conn, spec)
    assert synced is not None
    assert synced[2].newly_unlocked == 1

    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT a.id, a.game_id, a.key, a.title, a.description, a.source, a.platform,
                   u.unlocked_at, u.verification_level,
                   CASE WHEN u.unlocked_at IS NOT NULL THEN 1 ELSE 0 END AS unlocked
            FROM achievements a
            LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
            WHERE a.game_id = ?
            """,
            (gid,),
        ).fetchall()
    ]
    merged = deduplicate_catalog_rows(rows)
    assert len(merged) == 1
    assert merged[0]["title"] == "First Boss"
    assert merged[0]["unlocked"] is True


def test_steam_local_respects_active_account_and_never_bleeds_other_user(tmp_path: Path) -> None:
    steam_root = tmp_path / "Steam"
    stats_dir = steam_root / "appcache" / "stats"
    (steam_root / "config").mkdir(parents=True, exist_ok=True)
    # loginusers.vdf marks account 111 (76561197960265839) as mostrecent=1
    sid_111 = str(76561197960265728 + 111)
    (steam_root / "config" / "loginusers.vdf").write_text(
        f'"users" {{ "{sid_111}" {{ "MostRecent" "1" }} }}',
        encoding="utf-8",
    )
    # Account 111 has 0 unlocks; another user on the same PC (222) has ACH_FIRST_BOSS unlocked
    _build_steam_bins(stats_dir, "367520", "111", mask=0, unlock_ts=0)
    _build_steam_bins(stats_dir, "367520", "222", mask=1, unlock_ts=1712345678)

    # Active account 111 must NOT pull account 222's unlocks!
    items_111 = read_local_steam_achievements("367520", steam_root=steam_root, stats_dir=stats_dir)
    assert len(items_111) == 1
    assert items_111[0].key == "ACH_FIRST_BOSS"
    assert items_111[0].achieved is False

    # Passing account 222 explicitly DOES return account 222's unlocks
    sid_222 = str(76561197960265728 + 222)
    items_222 = read_local_steam_achievements(
        "367520", steam_root=steam_root, stats_dir=stats_dir, steam_id=sid_222
    )
    assert len(items_222) == 1
    assert items_222[0].achieved is True


def test_import_steam_privacy_blocked_falls_back_to_local_bin_and_reports(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "Hollow Knight")
    set_external_id(conn, gid, "steam", "367520")
    conn.close()
    set_plugin_enabled(tmp_path, "steam", True)

    class _FakeStore:
        def get(self, name: str) -> str | None:
            return "TEST_KEY_123" if name == "steam_api_key" else None

    local_unlock = [
        ImportedAchievement(
            key="ACH_FIRST_BOSS",
            title="First Boss",
            description="Defeat the first boss",
            achieved=True,
            unlocked_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            platform="steam",
        )
    ]

    server = make_server(db_path, port=0, credential_store=_FakeStore())
    port = server.server_address[1]
    import threading

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with (
            patch("achievement_tracker.server.fetch_owned_steam_games", return_value=None),
            patch(
                "achievement_tracker.server.fetch_steam_achievements",
                side_effect=PrivacyBlockedError("Steam Game details are private"),
            ),
            patch(
                "achievement_tracker.server.read_local_steam_achievements",
                return_value=local_unlock,
            ),
            patch("achievement_tracker.server.sync_steam_playtime"),
        ):
            with urlopen(f"http://127.0.0.1:{port}/api/csrf", timeout=10) as csrf_resp:
                csrf_token = json.loads(csrf_resp.read().decode("utf-8"))["csrf_token"]
            req = Request(
                f"http://127.0.0.1:{port}/api/actions/import-steam",
                data=json.dumps({"steam_id": "76561198000000001", "cache_icons": False}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": csrf_token},
                method="POST",
            )
            with urlopen(req, timeout=10) as resp:
                assert resp.status == HTTPStatus.OK
                data = json.loads(resp.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["newly_unlocked"] == 1
        assert data["privacy_blocked"] == 1
        assert data["local_fallback_games"] == 1
    finally:
        server.shutdown()
        server.server_close()


def test_import_steam_auto_registers_uninstalled_played_owned_games(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    # Start with a completely empty library (no installed games scanned yet)
    owned = [
        {"appid": "367520", "name": "Hollow Knight", "playtime_forever": 120, "has_community_visible_stats": True},
        {"appid": "123456", "name": "Never Played Backlog Game", "playtime_forever": 0, "has_community_visible_stats": True},
        {"appid": "431960", "name": "Wallpaper Engine", "playtime_forever": 500, "has_community_visible_stats": False},
    ]
    created = ensure_owned_steam_games_registered(conn, owned, only_played=True)
    assert created == 1
    names = [r[0] for r in conn.execute("SELECT name FROM games").fetchall()]
    assert names == ["Hollow Knight"]
    ext = conn.execute("SELECT external_id FROM game_external_ids WHERE platform = 'steam'").fetchone()
    assert ext is not None and ext[0] == "367520"
    conn.close()


def test_scan_device_achievement_files_matches_and_surfaces_coop_480(tmp_path: Path) -> None:
    from achievement_tracker.registry import add_executable

    conn = open_database(tmp_path / "tracker.db")
    gid_hk = add_game(conn, "Hollow Knight")
    set_external_id(conn, gid_hk, "steam", "367520")
    gid_cup = add_game(conn, "Cuphead")
    cup_dir = tmp_path / "MyGames" / "Cuphead"
    cup_dir.mkdir(parents=True)
    add_executable(conn, gid_cup, install_dir=str(cup_dir))
    gid_cel = add_game(conn, "Celeste")

    fake_appdata = tmp_path / "AppData"
    # 1. Matched by Steam AppID
    (fake_appdata / "Saves" / "367520").mkdir(parents=True)
    (fake_appdata / "Saves" / "367520" / "achievements.json").write_text(
        json.dumps({"ACH_1": {"earned_time": 1712345678}, "ACH_2": {"earned": False}}),
        encoding="utf-8",
    )
    # 2. Matched by install_dir
    (cup_dir / "achievements.ini").write_text("[ACH_BOSS]\nHaveAchieved=1\n", encoding="utf-8")
    # 3. Matched by parent folder name
    (fake_appdata / "Celeste").mkdir(parents=True)
    (fake_appdata / "Celeste" / "achievements.json").write_text(
        json.dumps({"ACH_SUMMIT": {"earned": True}}),
        encoding="utf-8",
    )
    # 4. Unmatched Spacewar co-op 480 file -> must still be surfaced with unlocked count!
    (fake_appdata / "Saves" / "480").mkdir(parents=True)
    (fake_appdata / "Saves" / "480" / "achievements.json").write_text(
        json.dumps({"NR_BOSS_1": {"earned": True}, "NR_BOSS_2": {"earned": True}}),
        encoding="utf-8",
    )

    hits = scan_device_achievement_files(conn, search_roots=[fake_appdata])
    by_reason = {(h.matched_game_name, h.match_reason): h for h in hits}
    assert ("Hollow Knight", "steam_appid") in by_reason
    assert by_reason[("Hollow Knight", "steam_appid")].unlocked_count == 1
    assert ("Cuphead", "install_dir") in by_reason
    assert by_reason[("Cuphead", "install_dir")].unlocked_count == 1
    assert ("Celeste", "folder_name") in by_reason
    assert by_reason[("Celeste", "folder_name")].unlocked_count == 1

    unmatched = [h for h in hits if h.matched_game_id is None]
    assert len(unmatched) == 1
    assert unmatched[0].appid_hint == "480"
    assert unmatched[0].unlocked_count == 2
    conn.close()


def test_scan_device_endpoint_requires_explicit_permission(tmp_path: Path) -> None:
    import threading
    from urllib.error import HTTPError

    db_path = tmp_path / "tracker.db"
    open_database(db_path).close()
    server = make_server(db_path, port=0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/csrf", timeout=10) as r:
            csrf = json.loads(r.read().decode("utf-8"))["csrf_token"]
        # Calling without permission_granted=true must be rejected with HTTP 400
        req = Request(
            f"http://127.0.0.1:{port}/api/actions/scan-device-achievement-files",
            data=json.dumps({}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            method="POST",
        )
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req, timeout=10)
        assert exc_info.value.code == HTTPStatus.BAD_REQUEST

        # Calling with permission_granted=true succeeds cleanly
        with patch("achievement_tracker.server.scan_device_achievement_files", return_value=[]):
            req_ok = Request(
                f"http://127.0.0.1:{port}/api/actions/scan-device-achievement-files",
                data=json.dumps({"permission_granted": True}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
                method="POST",
            )
            with urlopen(req_ok, timeout=10) as resp:
                assert resp.status == HTTPStatus.OK
                doc = json.loads(resp.read().decode("utf-8"))
        assert doc["ok"] is True
        assert doc["total_found"] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_generic_unencrypted_save_scanner_base64_gamemaker_and_progress(tmp_path: Path) -> None:
    import base64
    from achievement_tracker.game_saves import sync_generic_unencrypted_game_saves
    from achievement_tracker.registry import add_executable

    conn = open_database(tmp_path / "tracker.db")
    gid = add_game(conn, "Print I Love U")
    set_external_id(conn, gid, "steam", "4796160")
    install_dir = tmp_path / "Games" / "Print I Love U"
    _touch(install_dir / "pilu.exe", size=1000)
    add_executable(conn, gid, install_dir=str(install_dir))
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement(key="NOT_ALICE_3", title="Too much honesty", description=None, achieved=False, platform="steam"),
            ImportedAchievement(key="FAKE_ENDING", title="Infinite Loop Detected", description=None, achieved=False, platform="steam"),
            ImportedAchievement(key="HONESTY", title="Honesty", description=None, achieved=False, platform="steam"),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
    )

    fake_localappdata = tmp_path / "LocalAppData"
    save_file = fake_localappdata / "pilu" / "pilu.txt"
    save_file.parent.mkdir(parents=True)

    # 1. Partial progress (1/3): unlocks Tier-1 HONESTY immediately, but must NOT unlock NOT_ALICE_3 early!
    payload_1 = json.dumps(
        {"Too_Much_Honesty": 1.0, "GameFakeCompletd": 0.0, "Note_1": 1.0, "Note_2_Bad": 1.0, "language": "en"}
    ).encode("utf-8")
    save_file.write_text("a" * 80 + base64.b64encode(payload_1).decode("ascii"), encoding="utf-8")
    res1 = sync_generic_unencrypted_game_saves(conn, game_id=gid, search_roots=[(fake_localappdata, 1)])
    assert len(res1) == 1 and res1[0].newly_unlocked == 1

    # 2. Reaching 3/3 + fake ending unlocks NOT_ALICE_3 and FAKE_ENDING automatically!
    payload_2 = json.dumps({"Too_Much_Honesty": 3.0, "GameFakeCompletd": 1.0, "language": "en"}).encode("utf-8")
    save_file.write_text("b" * 80 + base64.b64encode(payload_2).decode("ascii"), encoding="utf-8")
    res2 = sync_generic_unencrypted_game_saves(conn, game_id=gid, search_roots=[(fake_localappdata, 1)])
    assert len(res2) == 1 and res2[0].newly_unlocked == 2
    conn.close()


def test_generic_unencrypted_save_scanner_ignores_non_achievement_stats(tmp_path: Path) -> None:
    from achievement_tracker.game_saves import sync_generic_unencrypted_game_saves
    from achievement_tracker.registry import add_executable

    conn = open_database(tmp_path / "tracker.db")
    gid = add_game(conn, "Indie Quest")
    add_executable(conn, gid, process_name="IndieQuest.exe")
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement(key="ACH_SECRET_BOSS", title="Defeat the Secret Boss", description=None, achieved=False, platform="steam"),
            ImportedAchievement(key="GOLD", title="Gold", description=None, achieved=False, platform="steam"),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
    )

    fake_appdata = tmp_path / "AppData"
    sdir = fake_appdata / "IndieQuest"
    sdir.mkdir(parents=True)
    # Generic stats like gold/level must NOT unlock "Gold"; explicit list + real key DO unlock!
    (sdir / "save.json").write_text(
        json.dumps({"gold": 500, "level": 12, "achievements": ["ACH_SECRET_BOSS"]}),
        encoding="utf-8",
    )
    res = sync_generic_unencrypted_game_saves(conn, game_id=gid, search_roots=[(fake_appdata, 1)])
    assert len(res) == 1 and res[0].newly_unlocked == 1
    unlocked_keys = [
        r[0]
        for r in conn.execute(
            "SELECT a.key FROM achievements a JOIN achievement_unlocks u ON u.achievement_id = a.id WHERE a.game_id = ?",
            (gid,),
        ).fetchall()
    ]
    assert unlocked_keys == ["ACH_SECRET_BOSS"]
    conn.close()



