from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from achievement_tracker.cli import main as cli_main
from achievement_tracker.discovery import (
    clean_folder_title,
    is_usable_pe_title,
    parse_vdf,
    register_discovered,
    resolve_title,
    scan_epic,
    scan_folder,
    scan_steam,
    scan_xbox,
    suggest_running_games,
)
from achievement_tracker.processes import FakeProcessProvider, ProcessInfo
from achievement_tracker.registry import add_executable, add_game, list_games, list_rules, load_matcher


def _touch(path: Path, size: int = 100) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"0" * size)
    return path


# -- VDF parsing & title resolution -------------------------------------------


def test_parse_vdf_handles_nested_blocks() -> None:
    vdf = '''
    "libraryfolders"
    {
        "0"
        {
            "path" "C:\\\\Program Files (x86)\\\\Steam"
        }
        "1"
        {
            "path" "F:\\\\SteamLibrary"
        }
    }
    '''
    parsed = parse_vdf(vdf)
    assert parsed["libraryfolders"]["0"]["path"] == r"C:\Program Files (x86)\Steam"
    assert parsed["libraryfolders"]["1"]["path"] == r"F:\SteamLibrary"


def test_clean_folder_title_preserves_real_words_and_acronyms() -> None:
    assert clean_folder_title("Welcome to the Game I") == "Welcome to the Game I"
    assert clean_folder_title("R.E.P.O") == "R.E.P.O"
    assert clean_folder_title("Undertale.v1.08") == "Undertale"
    assert clean_folder_title("Sally.Face.v1.5.42.Incl.ALL.DLC") == "Sally Face"
    assert clean_folder_title("Desktop Mate v1.10.4") == "Desktop Mate"
    assert clean_folder_title("Little.Misfortune") == "Little Misfortune"


def test_pe_title_filter_rejects_engine_and_tool_placeholders() -> None:
    for bad in (
        "BootstrapPackagedGame",
        "Godot Engine",
        "Made in GameMaker Studio 2",
        "WOLF RPG Editor",
        "${project_name}",
        "RuneStorm Steam Workshop Tool",
        "AstroneerLauncher",
        "OpenAL Installer",
        "Sentry Native SDK",
        "game.exe",
    ):
        assert not is_usable_pe_title(bad), bad
    assert is_usable_pe_title("UNDERTALE")
    assert is_usable_pe_title("ARMORED CORE VI FIRES OF RUBICON")


def test_title_waterfall_priority(tmp_path: Path) -> None:
    fake_exe = _touch(tmp_path / "b1.exe")
    # 1. Manifest wins over everything
    assert resolve_title(fake_exe, manifest_title="Black Myth: Wukong", pe_reader=lambda _: {"ProductName": "BootstrapPackagedGame"}) == (
        "Black Myth: Wukong",
        "manifest",
    )
    # 2. Catalog wins when no manifest
    zzz = _touch(tmp_path / "ZenlessZoneZero.exe")
    assert resolve_title(zzz, top_folder_name="ZenlessZoneZero Game", pe_reader=lambda _: {}) == (
        "Zenless Zone Zero",
        "catalog",
    )
    # 3. Clean PE title wins over folder when spaced/descriptive
    assert resolve_title(fake_exe, top_folder_name="Armored Core 6", pe_reader=lambda _: {"ProductName": "ARMORED CORE VI"}) == (
        "ARMORED CORE VI",
        "pe:ProductName",
    )
    # 4. Spaced folder beats jammed CamelCase PE title
    assert resolve_title(fake_exe, top_folder_name="Rift Of The Necro Dancer", pe_reader=lambda _: {"ProductName": "RiftOfTheNecroDancer"}) == (
        "Rift Of The Necro Dancer",
        "top_folder",
    )
    # 5. Generic PE falls through to top folder
    assert resolve_title(fake_exe, top_folder_name="Print I Love U", pe_reader=lambda _: {"ProductName": "${project_name}"}) == (
        "Print I Love U",
        "top_folder",
    )


# -- Steam / Epic / Folder scanning -------------------------------------------


def test_scan_steam_reads_libraries_skips_utilities_and_dedups(tmp_path: Path) -> None:
    steam = tmp_path / "Steam"
    extra = tmp_path / "ExtraLib"
    _touch(steam / "steamapps" / "common" / "Lethal Company" / "Lethal Company.exe", size=500)
    _touch(steam / "steamapps" / "common" / "wallpaper_engine" / "wallpaper64.exe", size=500)
    _touch(extra / "steamapps" / "common" / "BlackMythWukong" / "b1.exe", size=200)
    _touch(extra / "steamapps" / "common" / "BlackMythWukong" / "b1" / "Binaries" / "Win64" / "b1-Win64-Shipping.exe", size=800)

    vdf = f'''"libraryfolders" {{ "0" {{ "path" "{str(steam).replace(chr(92), chr(92)*2)}" }} "1" {{ "path" "{str(extra).replace(chr(92), chr(92)*2)}" }} }}'''
    (steam / "steamapps" / "libraryfolders.vdf").write_text(vdf, encoding="utf-8")

    (steam / "steamapps" / "appmanifest_1966720.acf").write_text(
        '"AppState" { "appid" "1966720" "name" "Lethal Company" "installdir" "Lethal Company" }',
        encoding="utf-8",
    )
    (steam / "steamapps" / "appmanifest_431960.acf").write_text(
        '"AppState" { "appid" "431960" "name" "Wallpaper Engine" "installdir" "wallpaper_engine" }',
        encoding="utf-8",
    )
    (extra / "steamapps" / "appmanifest_2358720.acf").write_text(
        '"AppState" { "appid" "2358720" "name" "Black Myth: Wukong" "installdir" "BlackMythWukong" }',
        encoding="utf-8",
    )
    # Duplicate manifest for same appid on second library
    (extra / "steamapps" / "appmanifest_1966720.acf").write_text(
        '"AppState" { "appid" "1966720" "name" "Lethal Company" "installdir" "Lethal Company" }',
        encoding="utf-8",
    )

    res = scan_steam(steam, pe_reader=lambda _: {})
    titles = {g.title for g in res.games}
    assert titles == {"Lethal Company", "Black Myth: Wukong"}
    skipped_names = {s.name for s in res.skipped}
    assert "Wallpaper Engine" in skipped_names
    assert any("duplicate Steam appid 1966720" in s.reason for s in res.skipped)


def test_scan_epic_manifest(tmp_path: Path) -> None:
    game_dir = tmp_path / "EpicGames" / "Hades"
    exe = _touch(game_dir / "x64" / "Hades.exe", size=1000)
    manifests = tmp_path / "Manifests"
    manifests.mkdir()
    (manifests / "hades.item").write_text(
        json.dumps(
            {
                "DisplayName": "Hades",
                "InstallLocation": str(game_dir),
                "LaunchExecutable": r"x64\Hades.exe",
            }
        ),
        encoding="utf-8",
    )
    res = scan_epic(manifests, pe_reader=lambda _: {})
    assert len(res.games) == 1
    assert res.games[0].title == "Hades"
    assert res.games[0].primary_exe == exe


def test_scan_epic_v2_installations_jsonl(tmp_path: Path) -> None:
    fn_dir = tmp_path / "EpicGames" / "Fortnite"
    fn_exe = _touch(fn_dir / "FortniteGame" / "Binaries" / "Win64" / "FortniteBootstrapper.exe", size=1000)
    old_dir = tmp_path / "EpicGames" / "RemovedGame"
    _touch(old_dir / "Removed.exe", size=500)

    v2 = tmp_path / "com.epicgames.eglv2"
    (v2 / "cache" / "prod").mkdir(parents=True)
    (v2 / "cache" / "prod" / "catalog-cache.json").write_text(
        json.dumps(
            {
                "items": {
                    "item-fn": {"item": {"id": "item-fn", "title": "Fortnite"}},
                }
            }
        ),
        encoding="utf-8",
    )
    lines = [
        json.dumps({"version": 1, "entries": 2}),
        json.dumps(
            {
                "installationId": "AAA",
                "dir": str(fn_dir),
                "itemId": "item-fn",
                "artifactId": "CodenameFn",
                "launchExecutable": "FortniteGame/Binaries/Win64/FortniteBootstrapper.exe",
            }
        ),
        # Second journal update for same installationId must not duplicate
        json.dumps(
            {
                "installationId": "AAA",
                "dir": str(fn_dir),
                "itemId": "item-fn",
                "artifactId": "CodenameFn",
                "launchExecutable": "FortniteGame/Binaries/Win64/FortniteBootstrapper.exe",
            }
        ),
        json.dumps({"installationId": "BBB", "dir": str(old_dir), "artifactId": "RemovedGame"}),
        json.dumps({"installationId": "BBB", "removed": True}),
    ]
    (v2 / "installations.jsonl").write_text("\n".join(lines), encoding="utf-8")

    res = scan_epic(eglv2_dir=v2, pe_reader=lambda _: {})
    assert len(res.games) == 1
    assert res.games[0].title == "Fortnite"
    assert res.games[0].launcher == "Epic"
    assert res.games[0].primary_exe == fn_exe


def test_scan_xbox_microsoft_game_config(tmp_path: Path) -> None:
    xbox_root = tmp_path / "XboxGames"
    game_dir = xbox_root / "Halo Infinite"
    exe = _touch(game_dir / "Content" / "HaloInfinite.exe", size=1000)
    (game_dir / "Content" / "MicrosoftGame.config").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<Game configVersion="1">
  <TitleId>79F1A001</TitleId>
  <ShellVisuals DefaultDisplayName="Halo Infinite" />
  <ExecutableList>
    <Executable Name="HaloInfinite.exe" Id="Game" />
  </ExecutableList>
</Game>
""",
        encoding="utf-8",
    )

    res = scan_xbox(roots=[xbox_root], pe_reader=lambda _: {})
    assert len(res.games) == 1
    assert res.games[0].title == "Halo Infinite"
    assert res.games[0].launcher == "Xbox"
    assert res.games[0].xbox_title_id == "79F1A001"
    assert res.games[0].primary_exe == exe


def test_scan_folder_filters_redist_helpers_and_handles_gog(tmp_path: Path) -> None:
    games_root = tmp_path / "Games"
    # Game with _Redist\oalinst.exe + real exe
    _touch(games_root / "Papers Please" / "_Redist" / "oalinst.exe", size=5000)
    real_pp = _touch(games_root / "Papers Please" / "PapersPlease.exe", size=1000)

    # Game with crashpad_handler.exe + real exe
    _touch(games_root / "Anime Shop Simulator" / "crashpad_handler.exe", size=5000)
    real_anime = _touch(games_root / "Anime Shop Simulator" / "Anime Shop Simulator.exe", size=1000)

    # Game with GOG info file
    _touch(games_root / "weird_gog_dir" / "game.exe", size=1000)
    (games_root / "weird_gog_dir" / "goggame-123.info").write_text(
        json.dumps({"name": "Cyberpunk 2077"}), encoding="utf-8"
    )

    # Empty folder with no exe -> reported in skipped
    (games_root / "Empty Game").mkdir(parents=True)

    res = scan_folder(games_root, pe_reader=lambda _: {})
    by_title = {g.title: g for g in res.games}
    assert set(by_title.keys()) == {"Papers Please", "Anime Shop Simulator", "Cyberpunk 2077"}
    assert by_title["Papers Please"].primary_exe == real_pp
    assert by_title["Anime Shop Simulator"].primary_exe == real_anime
    assert by_title["Cyberpunk 2077"].launcher == "GOG"
    assert len(res.skipped) == 1
    assert res.skipped[0].name == "Empty Game"


# -- Registration & live unregistered game suggestions ------------------------


def test_register_discovered_by_folder_and_idempotency(conn: sqlite3.Connection, tmp_path: Path, clock) -> None:
    games_root = tmp_path / "Games"
    _touch(games_root / "Mortal Shell" / "Dungeonhaven.exe", size=500)
    _touch(
        games_root / "Mortal Shell" / "Binaries" / "Win64" / "Dungeonhaven-Win64-Shipping.exe",
        size=900,
    )
    res = scan_folder(games_root, pe_reader=lambda _: {})

    first = register_discovered(conn, res.games, by_folder=True, clock=clock)
    assert len(first.added) == 1
    assert first.already_registered == []

    # Re-registering skips existing game cleanly
    second = register_discovered(conn, res.games, by_folder=True, clock=clock)
    assert second.added == []
    assert second.already_registered == ["Mortal Shell"]

    # Matcher recognises the Shipping binary AND excludes crash handlers
    gid = first.added[0][0]
    m = load_matcher(conn)
    assert m.match(
        ProcessInfo(1, "Dungeonhaven-Win64-Shipping.exe", str(games_root / "Mortal Shell" / "Binaries" / "Win64" / "Dungeonhaven-Win64-Shipping.exe"), 1.0)
    ) == {gid}
    assert m.match(
        ProcessInfo(2, "crashpad_handler.exe", str(games_root / "Mortal Shell" / "crashpad_handler.exe"), 1.0)
    ) == set()


def test_suggest_running_games_ignores_tracked_and_helpers(conn: sqlite3.Connection, tmp_path: Path, clock) -> None:
    games_root = tmp_path / "Games"
    tracked_id = add_game(conn, "Balatro", clock=clock)
    add_executable(conn, tracked_id, process_name="Balatro.exe", clock=clock)

    procs = [
        ProcessInfo(1, "Balatro.exe", str(games_root / "Balatro" / "Balatro.exe"), 1.0),
        ProcessInfo(2, "crashpad_handler.exe", str(games_root / "Silksong" / "crashpad_handler.exe"), 1.0),
        ProcessInfo(3, "Silksong.exe", str(games_root / "Hollow Knight Silksong" / "Silksong.exe"), 1.0),
        ProcessInfo(4, "notepad.exe", r"C:\Windows\notepad.exe", 1.0),
    ]
    suggestions = suggest_running_games(conn, procs, search_roots=[games_root], pe_reader=lambda _: {})
    assert len(suggestions) == 1
    assert suggestions[0].suggested_title == "Hollow Knight Silksong"
    assert suggestions[0].process_name == "Silksong.exe"


# -- CLI integration ----------------------------------------------------------


def test_cli_scan_folder_add_and_rename(db_path: Path, tmp_path: Path, capsys) -> None:
    games_root = tmp_path / "Games"
    _touch(games_root / "Balatro" / "Balatro.exe", size=1000)

    # Preview (read-only) does not modify DB
    assert cli_main(["--db", str(db_path), "scan", "--folder", str(games_root)]) == 0
    out = capsys.readouterr().out
    assert "Balatro" in out
    assert "1 found" in out

    # Add with --by-folder
    assert cli_main(["--db", str(db_path), "scan", "--folder", str(games_root), "--add", "--by-folder"]) == 0
    assert "registered 1 game(s)" in capsys.readouterr().out

    # Rename preserves history
    assert cli_main(["--db", str(db_path), "rename-game", "Balatro", "Balatro (PC)"]) == 0
    assert "renamed 'Balatro' -> 'Balatro (PC)'" in capsys.readouterr().out

    # list-games displays dir= rule
    assert cli_main(["--db", str(db_path), "list-games"]) == 0
    lg = capsys.readouterr().out
    assert "Balatro (PC)" in lg
    assert "dir=" in lg


def test_cli_scan_running(db_path: Path, tmp_path: Path, capsys) -> None:
    games_root = tmp_path / "Games"
    provider = FakeProcessProvider(
        [ProcessInfo(99, "Signalis.exe", str(games_root / "SIGNALIS" / "Signalis.exe"), 1.0)]
    )
    assert (
        cli_main(
            ["--db", str(db_path), "scan", "--running", "--folder", str(games_root)],
            provider_factory=lambda: provider,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "running: SIGNALIS" in out


def test_find_local_steam_id_reads_most_recent(tmp_path: Path) -> None:
    from achievement_tracker.discovery import find_local_steam_id

    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "loginusers.vdf").write_text(
        '''"users"
        {
            "76561198000000001" { "MostRecent" "0" }
            "76561198000000002" { "MostRecent" "1" }
        }''',
        encoding="utf-8",
    )
    assert find_local_steam_id(tmp_path) == "76561198000000002"


def test_games_vs_apps_discovery_filtering_reclassify_and_exclusion(tmp_path: Path) -> None:
    import json
    import threading
    from http.client import HTTPConnection

    from achievement_tracker.db import open_database
    from achievement_tracker.discovery import is_non_game_app, reclassify_known_apps
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import add_executable, add_game, load_matcher
    from achievement_tracker.scoring import load_profile_score
    from achievement_tracker.server import build_summary, make_server
    from achievement_tracker.unlocks import record_imported_achievements

    # 1. Pure classifier catches Desktop Mate (with version), Wallpaper Engine, Minecraft Launcher
    assert is_non_game_app("Desktop Mate v1.10.4") is True
    assert is_non_game_app("Wallpaper Engine") is True
    assert is_non_game_app("Minecraft Launcher") is True
    assert is_non_game_app("ELDEN RING") is False
    assert is_non_game_app("Minecraft") is False

    # 2. scan_folder automatically skips non-game apps/launchers while keeping real games
    games_root = tmp_path / "Games"
    for folder, exe in [
        ("Desktop Mate v1.10.4", "App.exe"),
        ("Minecraft Launcher", "Start.exe"),
        ("Hollow Knight", "hollow_knight.exe"),
    ]:
        d = games_root / folder
        d.mkdir(parents=True)
        (d / exe).write_bytes(b"MZ")
    scanned = scan_folder(games_root, pe_reader=lambda _p: {})
    assert [g.title for g in scanned.games] == ["Hollow Knight"]
    assert {s.name for s in scanned.skipped} == {"Desktop Mate", "Minecraft Launcher"}

    # 3. Existing apps in SQLite get reclassified and excluded from matcher, KPIs, and XP
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    er_id = add_game(conn, "ELDEN RING")
    add_executable(conn, er_id, process_name="eldenring.exe")
    dm_id = add_game(conn, "Desktop Mate")
    add_executable(conn, dm_id, process_name="DesktopMate.exe")
    ml_id = add_game(conn, "Minecraft Launcher")
    add_executable(conn, ml_id, process_name="MinecraftLauncher.exe")
    record_imported_achievements(
        conn,
        game_id=dm_id,
        items=[ImportedAchievement("DM1", "Pet Desktop", None, True, platform="steam", grade="gold")],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
    )

    moved = reclassify_known_apps(conn)
    assert set(moved) == {"Desktop Mate", "Minecraft Launcher"}

    # load_matcher() ignores entries marked category='app' (never triggers Now Playing!)
    m = load_matcher(conn)
    assert m.match(ProcessInfo(1, "eldenring.exe", None, 1.0)) == {er_id}
    assert m.match(ProcessInfo(2, "DesktopMate.exe", None, 1.0)) == set()
    assert m.match(ProcessInfo(3, "MinecraftLauncher.exe", None, 1.0)) == set()

    # Summary & XP exclude apps from game_count, total_unlocks, and total_xp
    summary = build_summary(conn)
    assert summary["game_count"] == 1
    assert summary["app_count"] == 2
    assert summary["total_unlocks"] == 0
    assert load_profile_score(conn).total_xp == 0
    conn.close()

    # 4. Dashboard API lets user reclassify an entry back to 'game' or to 'app'
    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        host = f"127.0.0.1:{port}"
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        body = json.dumps({"game_id": dm_id, "category": "game"}).encode()
        c.request(
            "POST",
            "/api/actions/set-game-category",
            body=body,
            headers={
                "Host": host,
                "Origin": f"http://{host}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(body)),
            },
        )
        r1 = c.getresponse()
        assert r1.status == 200 and json.loads(r1.read())["category"] == "game"

        body2 = b"{}"
        c.request(
            "POST",
            "/api/actions/classify-apps",
            body=body2,
            headers={
                "Host": host,
                "Origin": f"http://{host}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(body2)),
            },
        )
        r2 = c.getresponse()
        assert r2.status == 200 and json.loads(r2.read())["reclassified"] == ["Desktop Mate"]
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_console_device_inference_and_custom_override(tmp_path: Path) -> None:
    import json
    import threading
    from http.client import HTTPConnection

    from achievement_tracker.db import open_database
    from achievement_tracker.registry import add_executable, add_game, set_external_id
    from achievement_tracker.server import build_summary, make_server

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    zzz = add_game(conn, "Zenless Zone Zero")
    add_executable(conn, zzz, process_name="ZenlessZoneZero.exe")
    set_external_id(conn, zzz, "psn", "NPWR32100_00", extra={"psn_platform": "PS5"})

    bb = add_game(conn, "Bloodborne")
    set_external_id(conn, bb, "psn", "NPWR06666_00", extra={"psn_platform": "PS4"})

    halo = add_game(conn, "Halo Infinite")
    set_external_id(conn, halo, "xbox", "TITLE_HALO")

    summary = build_summary(conn)
    by_name = {g["name"]: g for g in summary["games"]}
    assert by_name["Zenless Zone Zero"]["devices"] == ["pc", "ps5"]
    assert by_name["Bloodborne"]["devices"] == ["ps4"]
    assert by_name["Halo Infinite"]["devices"] == ["xbox"]
    conn.close()

    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        host = f"127.0.0.1:{port}"
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        def _post(payload: dict) -> tuple[int, dict]:
            b = json.dumps(payload).encode()
            c.request(
                "POST",
                "/api/actions/set-game-devices",
                body=b,
                headers={
                    "Host": host,
                    "Origin": f"http://{host}",
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf,
                    "Content-Length": str(len(b)),
                },
            )
            r = c.getresponse()
            return r.status, json.loads(r.read())

        st1, d1 = _post({"game_id": zzz, "devices": ["mobile", "pc", "ps5"]})
        assert st1 == 200 and d1["devices"] == ["pc", "ps5", "mobile"]

        st_bad, _ = _post({"game_id": zzz, "devices": ["gameboy_color"]})
        assert st_bad == 400

        # Verify summary reflects custom devices
        c.request("GET", "/api/summary", headers={"Host": host})
        s2 = json.loads(c.getresponse().read())
        zzz_s = next(g for g in s2["games"] if g["id"] == zzz)
        assert zzz_s["devices"] == ["pc", "ps5", "mobile"]
        assert zzz_s["devices_custom"] is True

        # Reset back to auto-detected devices
        st_rst, d_rst = _post({"game_id": zzz, "devices": None})
        assert st_rst == 200 and d_rst["devices"] is None
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)
