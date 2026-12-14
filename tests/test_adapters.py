from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from achievement_tracker import paths
from achievement_tracker.adapters import AdapterError, HttpResponse, PrivacyBlockedError, UrllibFetcher
from achievement_tracker.adapters.retroachievements import fetch_retroachievements
from achievement_tracker.adapters.steam import fetch_steam_achievements
from achievement_tracker.cli import main as cli_main
from achievement_tracker.credentials import MemoryCredentialStore, resolve_secret
from achievement_tracker.plugins import (
    PluginDisabledError,
    PluginError,
    PluginManifestError,
    discover_plugins,
    load_manifest_file,
    parse_manifest,
    run_external_plugin,
    set_plugin_enabled,
)
from achievement_tracker.registry import add_executable, add_game
from achievement_tracker.unlocks import evaluate_database, list_unlocks, record_imported_achievements

REPO_ROOT = Path(__file__).resolve().parent.parent


class FakeFetcher:
    def __init__(self, responses: dict[str, HttpResponse]) -> None:
        self._responses = responses
        self.requested_urls: list[str] = []

    def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
        self.requested_urls.append(url)
        for prefix, resp in self._responses.items():
            if prefix in url:
                return resp
        return HttpResponse(status=404, body=b"{}")


# -- Plugin manifest & disabled-by-default security ---------------------------


@pytest.mark.parametrize(
    "doc",
    [
        [],
        {"schema_version": 2, "id": "ok", "name": "N", "version": "1", "source": "platform_import", "permissions": []},
        {"schema_version": 1, "id": "BAD ID!", "name": "N", "version": "1", "source": "platform_import", "permissions": []},
        {"schema_version": 1, "id": "ok", "name": "N", "version": "1", "source": "tracker_auto", "permissions": []},
        {"schema_version": 1, "id": "ok", "name": "N", "version": "1", "source": "platform_import", "permissions": ["write_memory"]},
        {"schema_version": 1, "id": "ok", "name": "N", "version": "1", "source": "platform_import", "permissions": [], "trust": "external"},
        {"schema_version": 1, "id": "ok", "name": "N", "version": "1", "source": "platform_import", "permissions": [], "trust": "external", "entrypoint": "../escape.py"},
        {"schema_version": 1, "id": "ok", "name": "N", "version": "1", "source": "platform_import", "permissions": [], "trust": "builtin", "unknown": 1},
    ],
)
def test_invalid_plugin_manifests_rejected(doc) -> None:
    with pytest.raises(PluginManifestError):
        parse_manifest(doc)


def test_plugins_are_disabled_by_default(tmp_path: Path) -> None:
    with pytest.raises(PluginDisabledError):
        fetch_steam_achievements(api_key="k", steam_id="76561198000000000", app_id=123, data_dir=tmp_path)
    with pytest.raises(PluginDisabledError):
        fetch_retroachievements(api_key="k", username="dolph", ra_game_id=123, data_dir=tmp_path)


def test_urllib_fetcher_refuses_disallowed_hosts_and_http() -> None:
    fetcher = UrllibFetcher(frozenset({"api.steampowered.com"}))
    with pytest.raises(AdapterError):
        fetcher.get("http://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/")
    with pytest.raises(AdapterError):
        fetcher.get("https://evil.example/steal")


# -- Steam read-only adapter --------------------------------------------------


def test_steam_import_records_platform_import_separate_from_tracker_auto(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    gid = add_game(conn, "ELDEN RING NIGHTREIGN", clock=clock)
    add_executable(conn, gid, process_name="nightreign.exe", clock=clock)
    conn.execute(
        "INSERT INTO sessions (game_id, started_at, last_seen_at) VALUES (?, '2026-01-01T12:00:00.000Z', '2026-01-01T12:05:00.000Z')",
        (gid,),
    )
    evaluate_database(conn, clock=clock)  # unlocks tracker_auto 'first_launch'

    set_plugin_enabled(tmp_path, "steam", True)
    fetcher = FakeFetcher(
        {
            "GetSchemaForGame": HttpResponse(
                200,
                json.dumps(
                    {
                        "game": {
                            "availableGameStats": {
                                "achievements": [
                                    {"name": "first_launch", "displayName": "Nightfarer", "description": "Enter Limveld."},
                                    {"name": "boss_1", "displayName": "Fell Omen", "description": "Defeat the first boss."},
                                ]
                            }
                        }
                    }
                ).encode("utf-8"),
            ),
            "GetPlayerAchievements": HttpResponse(
                200,
                json.dumps(
                    {
                        "playerstats": {
                            "success": True,
                            "achievements": [
                                {"apiname": "first_launch", "achieved": 1, "unlocktime": 1767268800},
                                {"apiname": "boss_1", "achieved": 0, "unlocktime": 0},
                            ],
                        }
                    }
                ).encode("utf-8"),
            ),
        }
    )

    items = fetch_steam_achievements(
        api_key="test-key", steam_id="76561198000000000", app_id=2622380, data_dir=tmp_path, fetcher=fetcher
    )
    assert len(items) == 2
    first = record_imported_achievements(
        conn,
        game_id=gid,
        items=items,
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
        clock=clock,
    )
    assert first.definitions_seen == 2
    assert first.newly_unlocked == 1
    assert first.already_unlocked == 0

    # Re-importing is idempotent
    second = record_imported_achievements(
        conn,
        game_id=gid,
        items=items,
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
        clock=clock,
    )
    assert second.newly_unlocked == 0
    assert second.already_unlocked == 1

    # Both tracker_auto and platform_import 'first_launch' coexist without mixing
    unlocks = list_unlocks(conn, game_id=gid)
    sources = {(u.key, u.source, u.verification_level, u.origin) for u in unlocks}
    assert ("first_launch", "tracker_auto", "rule_derived", "rules_engine") in sources
    assert ("first_launch", "platform_import", "platform_verified", "platform_import") in sources


def test_steam_private_profile_raises_clear_privacy_error(tmp_path: Path) -> None:
    set_plugin_enabled(tmp_path, "steam", True)
    fetcher = FakeFetcher(
        {
            "GetSchemaForGame": HttpResponse(200, b'{"game":{}}'),
            "GetPlayerAchievements": HttpResponse(
                500, b'{"playerstats":{"error":"Profile is not public","success":false}}'
            ),
        }
    )
    with pytest.raises(PrivacyBlockedError, match="Public"):
        fetch_steam_achievements(
            api_key="test-key", steam_id="76561198000000000", app_id=2622380, data_dir=tmp_path, fetcher=fetcher
        )


# -- RetroAchievements read-only adapter --------------------------------------


def test_retroachievements_import_records_emulator_provenance(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    gid = add_game(conn, "Dragster", clock=clock)
    set_plugin_enabled(tmp_path, "retroachievements", True)
    fetcher = FakeFetcher(
        {
            "API_GetGameInfoAndUserProgress": HttpResponse(
                200,
                json.dumps(
                    {
                        "ID": 14402,
                        "Title": "Dragster",
                        "Achievements": {
                            "79434": {
                                "ID": 79434,
                                "Title": "Novice Dragster Driver 1",
                                "Description": "Finish a race.",
                                "Points": 5,
                                "DateEarned": "2026-01-01 12:00:00",
                                "DateEarnedHardcore": "2026-01-01 12:00:00",
                            },
                            "79435": {
                                "ID": 79435,
                                "Title": "Speed Demon",
                                "Description": "Under 6 seconds.",
                                "Points": 25,
                            },
                        },
                    }
                ).encode("utf-8"),
            )
        }
    )
    items = fetch_retroachievements(
        api_key="ra-key", username="dolph", ra_game_id=14402, data_dir=tmp_path, fetcher=fetcher
    )
    summary = record_imported_achievements(
        conn,
        game_id=gid,
        items=items,
        source="emulator",
        origin="emulator",
        verification_level="platform_verified",
        adapter_id="retroachievements",
        clock=clock,
    )
    assert summary.definitions_seen == 2
    assert summary.newly_unlocked == 1
    unlocks = list_unlocks(conn, game_id=gid)
    assert len(unlocks) == 1
    assert unlocks[0].source == "emulator"
    assert unlocks[0].verification_level == "platform_verified"
    assert unlocks[0].origin == "emulator"
    assert unlocks[0].unlocked_at == "2026-01-01T12:00:00.000Z"


# -- Out-of-process external plugin runner & stripped env ---------------------


def test_external_save_reader_runs_out_of_process_and_strips_secrets(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch, clock
) -> None:
    manifest = load_manifest_file(REPO_ROOT / "sdk" / "example_save_reader" / "manifest.json")
    save_file = tmp_path / "save.json"
    save_file.write_text(
        json.dumps(
            {
                "updated_at": "2026-01-02T15:00:00.000Z",
                "flags": {"tutorial_complete": True, "boss_defeated": False},
            }
        ),
        encoding="utf-8",
    )

    # Disabled by default!
    with pytest.raises(PluginDisabledError):
        run_external_plugin(manifest, {"save_path": str(save_file)}, data_dir=tmp_path)

    set_plugin_enabled(tmp_path, manifest.id, True)
    items = run_external_plugin(manifest, {"save_path": str(save_file)}, data_dir=tmp_path)
    assert len(items) == 1
    assert items[0].key == "save_tutorial" and items[0].achieved is True

    # Confirm an external plugin cannot see ambient STEAM_API_KEY in its stripped env
    spy_dir = tmp_path / "plugins" / "env-spy"
    spy_dir.mkdir(parents=True)
    (spy_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "env-spy",
                "name": "Env Spy",
                "version": "1.0.0",
                "source": "game_connector",
                "permissions": ["read_files"],
                "trust": "external",
                "entrypoint": "spy.py",
            }
        ),
        encoding="utf-8",
    )
    (spy_dir / "spy.py").write_text(
        'import json, os; print(json.dumps({"achievements":[{"key":"k","title":os.environ.get("STEAM_API_KEY","SAFE"),"achieved":False}]}))',
        encoding="utf-8",
    )
    monkeypatch.setenv("STEAM_API_KEY", "top-secret-key")
    discovered = discover_plugins(tmp_path / "plugins")
    set_plugin_enabled(tmp_path, "env-spy", True)
    spy_items = run_external_plugin(discovered["env-spy"], {}, data_dir=tmp_path)
    assert spy_items[0].title == "SAFE"

    # Malformed output from external plugin fails cleanly
    (spy_dir / "spy.py").write_text('print("not json")', encoding="utf-8")
    with pytest.raises(PluginError, match="invalid JSON"):
        run_external_plugin(discovered["env-spy"], {}, data_dir=tmp_path)


# -- Credentials & CLI --------------------------------------------------------


def test_resolve_secret_prefers_env_then_store(monkeypatch) -> None:
    store = MemoryCredentialStore({"steam_api_key": "from-store"})
    monkeypatch.delenv("STEAM_API_KEY", raising=False)
    assert resolve_secret("steam_api_key", store=store) == "from-store"
    monkeypatch.setenv("STEAM_API_KEY", "from-env")
    assert resolve_secret("steam_api_key", store=store) == "from-env"


def test_cli_plugin_enable_disable_and_list(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(paths.ENV_APP_DIR, str(tmp_path))
    (tmp_path / paths.PORTABLE_FLAG_NAME).write_text("", encoding="utf-8")

    assert cli_main(["plugin", "list"]) == 0
    out = capsys.readouterr().out
    assert "[disabled] steam" in out
    assert "[disabled] retroachievements" in out

    assert cli_main(["plugin", "enable", "steam"]) == 0
    assert "enabled" in capsys.readouterr().out

    assert cli_main(["plugin", "list"]) == 0
    assert "[enabled ] steam" in capsys.readouterr().out

    assert cli_main(["plugin", "disable", "steam"]) == 0
    assert "disabled" in capsys.readouterr().out


def test_validate_secret_shape_catches_extra_text() -> None:
    from achievement_tracker.cli import _validate_secret_shape

    assert _validate_secret_shape("steam_api_key", "a" * 32) == "a" * 32
    with pytest.raises(ValueError, match="32 hex"):
        _validate_secret_shape("steam_api_key", "Key: " + "a" * 32)

    assert _validate_secret_shape("psn_npsso", '{"npsso":"' + "B" * 64 + '"}') == "B" * 64
    with pytest.raises(ValueError, match="64 letters/digits"):
        _validate_secret_shape("psn_npsso", "not-a-token")


def test_cli_import_steam_all_falls_back_to_schema_on_per_game_privacy(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from achievement_tracker import cli as cli_mod
    from achievement_tracker.db import open_database
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import set_external_id

    monkeypatch.setenv(paths.ENV_APP_DIR, str(tmp_path))
    (tmp_path / paths.PORTABLE_FLAG_NAME).write_text("", encoding="utf-8")
    monkeypatch.setenv("STEAM_API_KEY", "a" * 32)
    db_file = tmp_path / "data" / "tracker.db"
    conn = open_database(db_file)
    try:
        g_pub = add_game(conn, "Public Game")
        g_priv = add_game(conn, "Shared Game")
        set_external_id(conn, g_pub, "steam", "100")
        set_external_id(conn, g_priv, "steam", "200")
    finally:
        conn.close()

    def fake_fetch(*, api_key, steam_id, app_id, data_dir):
        if str(app_id) == "200":
            raise PrivacyBlockedError("Steam returned HTTP 403")
        return [
            ImportedAchievement(
                key="pub_1", title="Public Ach", description=None, achieved=True, platform="steam"
            )
        ]

    def fake_schema(*, api_key, app_id, data_dir):
        assert str(app_id) == "200"
        return [
            ImportedAchievement(
                key="priv_1", title="Catalog Ach", description=None, achieved=False, platform="steam"
            )
        ]

    monkeypatch.setattr(cli_mod, "fetch_steam_achievements", fake_fetch)
    monkeypatch.setattr(cli_mod, "fetch_steam_schema_only", fake_schema)

    assert cli_main(["--db", str(db_file), "import-steam", "--all", "--steam-id", "76561198000000000"]) == 0
    out = capsys.readouterr().out
    assert "1 synced" in out
    assert "1 private/unowned (catalog only)" in out
    assert "2 definitions, 1 newly unlocked" in out


def test_search_steam_app_by_title_and_cli_match_steam_catalog(tmp_path: Path, monkeypatch, capsys) -> None:
    from achievement_tracker import cli as cli_mod
    from achievement_tracker.adapters.steam import SteamStoreMatch, search_steam_app_by_title
    from achievement_tracker.db import open_database
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import list_external_ids

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # Disabled by default
    with pytest.raises(PluginDisabledError):
        search_steam_app_by_title("Drunken Goddess Reflux", data_dir=data_dir)

    set_plugin_enabled(data_dir, "steam", True)
    fake = FakeFetcher(
        {
            "storesearch": HttpResponse(
                status=200,
                body=json.dumps(
                    {
                        "items": [
                            {"type": "app", "id": 4150720, "name": "Drunken Goddess Reflux™"},
                            {"type": "app", "id": 9999999, "name": "Drunken Goddess Reflux 2"},
                        ]
                    }
                ).encode("utf-8"),
            )
        }
    )
    hit = search_steam_app_by_title("Drunken Goddess Reflux v1.0.2", data_dir=data_dir, fetcher=fake)
    assert hit == SteamStoreMatch(app_id="4150720", name="Drunken Goddess Reflux™")

    # Rejects non-exact matches (never mis-links a sequel)
    assert search_steam_app_by_title("Unrelated Title", data_dir=data_dir, fetcher=fake) is None

    # CLI match-steam-catalog --sync-schemas
    db_file = data_dir / "tracker.db"
    conn = open_database(db_file)
    try:
        gid = add_game(conn, "Anomalous Coffee Machine")
    finally:
        conn.close()

    monkeypatch.setenv("STEAM_API_KEY", "b" * 32)
    monkeypatch.setattr(
        cli_mod,
        "search_steam_app_by_title",
        lambda name, *, data_dir: SteamStoreMatch(app_id="3210000", name=name),
    )
    monkeypatch.setattr(
        cli_mod,
        "fetch_steam_schema_only",
        lambda *, api_key, app_id, data_dir: [
            ImportedAchievement("CUP_1", "Cup of Word", "Discover your first word.", False, platform="steam")
        ],
    )
    assert cli_main(["--db", str(db_file), "match-steam-catalog", "--sync-schemas", "--cache-icons"]) == 0
    out = capsys.readouterr().out
    assert "linked Anomalous Coffee Machine -> steam:3210000 (1 achievements)" in out
    assert "icons cached:" in out
    conn = open_database(db_file)
    try:
        links = list_external_ids(conn, game_id=gid)
        assert [(e.platform, e.external_id) for e in links] == [("steam", "3210000")]
    finally:
        conn.close()


def test_folder_scan_reads_steam_appid_txt_and_auto_enrich_gracefully(tmp_path: Path) -> None:
    from achievement_tracker.adapters.steam import SteamStoreMatch, auto_enrich_game_catalogs
    from achievement_tracker.db import open_database
    from achievement_tracker.discovery import register_discovered, scan_folder
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import list_external_ids

    games_dir = tmp_path / "Games"
    g1 = games_dir / "Drunken Goddess Reflux"
    g1.mkdir(parents=True)
    (g1 / "game.exe").write_bytes(b"MZ" + b"\x00" * 64)
    (g1 / "steam_appid.txt").write_text("4150720\n", encoding="utf-8")

    g2 = games_dir / "Anomalous Coffee Machine"
    g2.mkdir(parents=True)
    (g2 / "acm.exe").write_bytes(b"MZ" + b"\x00" * 64)

    scanned = scan_folder(games_dir, pe_reader=lambda _p: {})
    by_title = {g.title: g for g in scanned.games}
    assert by_title["Drunken Goddess Reflux"].steam_appid == "4150720"
    assert by_title["Anomalous Coffee Machine"].steam_appid is None

    data_dir = tmp_path / "data"
    conn = open_database(data_dir / "tracker.db")
    try:
        reg = register_discovered(conn, scanned.games)
        gids = [gid for gid, _ in reg.added]

        # With steam plugin disabled: still reads offline local .bin for g1 (4150720), makes zero online calls!
        called_online = []
        res_offline = auto_enrich_game_catalogs(
            conn,
            gids,
            data_dir=data_dir,
            api_key="x" * 32,
            delay=0.0,
            local_reader=lambda aid: (
                [ImportedAchievement("DGR_1", "First Pour", None, False, platform="steam")]
                if str(aid) == "4150720"
                else []
            ),
            search_fn=lambda name, *, data_dir: called_online.append(name),
        )
        assert called_online == []
        assert res_offline.definitions_imported == 1

        # With steam plugin enabled: matches g2 by title and fetches its schema automatically!
        set_plugin_enabled(data_dir, "steam", True)
        res_online = auto_enrich_game_catalogs(
            conn,
            gids,
            data_dir=data_dir,
            api_key="x" * 32,
            delay=0.0,
            local_reader=lambda _aid: [],
            search_fn=lambda name, *, data_dir: SteamStoreMatch("3210000", name),
            schema_fn=lambda *, api_key, app_id, data_dir: [
                ImportedAchievement("ACM_1", "Cup of Word", "Discover 1 word.", False, platform="steam")
            ],
        )
        assert res_online.matched_appids == 1
        assert res_online.definitions_imported == 1
        all_links = {(e.platform, e.external_id) for e in list_external_ids(conn)}
        assert ("steam", "4150720") in all_links
        assert ("steam", "3210000") in all_links
    finally:
        conn.close()


def test_search_steam_app_fuzzy_editions_apostrophes_and_sequel_guard(tmp_path: Path) -> None:
    from achievement_tracker.adapters.steam import SteamStoreMatch, search_steam_app_by_title

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    set_plugin_enabled(data_dir, "steam", True)

    def _make_fetcher(items: list[dict]) -> FakeFetcher:
        return FakeFetcher(
            {"storesearch": HttpResponse(status=200, body=json.dumps({"items": items}).encode("utf-8"))}
        )

    # 1. Apostrophe stripping & non-base (Demo / Soundtrack) filtering
    f1 = _make_fetcher(
        [
            {"type": "app", "id": 1001, "name": "Baldi's Basics Plus Demo"},
            {"type": "app", "id": 1002, "name": "Baldi's Basics Plus - Soundtrack"},
            {"type": "app", "id": 1275890, "name": "Baldi's Basics Plus"},
        ]
    )
    assert search_steam_app_by_title("Baldis Basics Plus", data_dir=data_dir, fetcher=f1) == SteamStoreMatch(
        "1275890", "Baldi's Basics Plus"
    )

    # 2. Dot-separated version & edition noise + multiple exact entries picks top result
    f2 = _make_fetcher(
        [
            {"type": "app", "id": 541570, "name": "Sally Face"},
            {"type": "app", "id": 999999, "name": "Sally Face"},
        ]
    )
    assert search_steam_app_by_title(
        "Sally.Face.v1.5.42.Incl.ALL.DLC", data_dir=data_dir, fetcher=f2
    ) == SteamStoreMatch("541570", "Sally Face")

    # 3. Fuzzy typo / contraction matching
    f3 = _make_fetcher([{"type": "app", "id": 222222, "name": "Vending Machine Co."}])
    assert search_steam_app_by_title("Vending Mahine Co", data_dir=data_dir, fetcher=f3) == SteamStoreMatch(
        "222222", "Vending Machine Co."
    )

    f4 = _make_fetcher([{"type": "app", "id": 333333, "name": "No, I'm not a Human"}])
    assert search_steam_app_by_title("No I not a Human", data_dir=data_dir, fetcher=f4) == SteamStoreMatch(
        "333333", "No, I'm not a Human"
    )

    # 4. Strict sequel guard: never fuzzy-match across mismatched numbers / Roman numerals
    f_seq = _make_fetcher([{"type": "app", "id": 444444, "name": "Hollow Knight 2"}])
    assert search_steam_app_by_title("Hollow Knight", data_dir=data_dir, fetcher=f_seq) is None

    f_ds = _make_fetcher([{"type": "app", "id": 555555, "name": "Dark Souls 3"}])
    assert search_steam_app_by_title("Dark Souls 2", data_dir=data_dir, fetcher=f_ds) is None


def test_auto_enrich_reads_existing_install_dir_steam_appid_and_skips_apps(tmp_path: Path) -> None:
    from achievement_tracker.adapters.steam import auto_enrich_game_catalogs
    from achievement_tracker.db import open_database
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import add_executable, list_external_ids, set_game_category

    data_dir = tmp_path / "data"
    install_dir = tmp_path / "FolderGame"
    install_dir.mkdir(parents=True)
    (install_dir / "steam_appid.txt").write_text("777777\n", encoding="utf-8")

    conn = open_database(data_dir / "tracker.db")
    try:
        gid_game = add_game(conn, "Existing Folder Game")
        add_executable(conn, gid_game, install_dir=str(install_dir))
        gid_app = add_game(conn, "Wallpaper Engine")
        set_game_category(conn, gid_app, "app")

        # Steam plugin intentionally disabled -> offline Step 0 steam_appid.txt + local .bin still works!
        res = auto_enrich_game_catalogs(
            conn,
            [gid_game, gid_app],
            data_dir=data_dir,
            delay=0.0,
            local_reader=lambda aid: (
                [ImportedAchievement("ACH_1", "Found Offline", None, False, platform="steam")]
                if str(aid) == "777777"
                else []
            ),
        )
        assert res.checked == 1  # app skipped
        assert res.matched_appids == 1
        assert res.definitions_imported == 1
        assert [(e.platform, e.external_id) for e in list_external_ids(conn, game_id=gid_game)] == [
            ("steam", "777777")
        ]
    finally:
        conn.close()


def test_sync_steam_descriptions_and_hidden_populates_hidden_desc_and_flag(tmp_path: Path) -> None:
    from achievement_tracker.adapters.steam import (
        fetch_steam_schema_only,
        sync_steam_descriptions_and_hidden,
    )
    from achievement_tracker.db import open_database
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import set_external_id
    from achievement_tracker.unlocks import record_imported_achievements

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    set_plugin_enabled(data_dir, "steam", True)

    fake = FakeFetcher(
        {
            "GetSchemaForGame": HttpResponse(
                status=200,
                body=json.dumps(
                    {
                        "game": {
                            "availableGameStats": {
                                "achievements": [
                                    {"name": "SECRET_BOSS", "displayName": "Alt+F4", "hidden": 1},
                                ]
                            }
                        }
                    }
                ).encode("utf-8"),
            ),
            "GetGameAchievements": HttpResponse(
                status=200,
                body=json.dumps(
                    {
                        "response": {
                            "achievements": [
                                {
                                    "internal_name": "SECRET_BOSS",
                                    "localized_name": "Alt+F4",
                                    "localized_desc": "Defeat DOWNLOAD WINDOW.",
                                    "hidden": True,
                                    "player_percent_unlocked": "55.2",
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
        }
    )

    # 1. fetch_steam_schema_only automatically supplements missing hidden description from GetGameAchievements/v1
    fetched = fetch_steam_schema_only(api_key="a" * 32, app_id="1150690", data_dir=data_dir, fetcher=fake)
    assert len(fetched) == 1
    assert fetched[0].description == "Defeat DOWNLOAD WINDOW."
    assert fetched[0].is_hidden is True
    assert fetched[0].rarity_percent == 55.2

    # 2. sync_steam_descriptions_and_hidden backfills existing DB rows that lack description or is_hidden
    conn = open_database(data_dir / "tracker.db")
    try:
        gid = add_game(conn, "OMORI")
        set_external_id(conn, gid, "steam", "1150690")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[ImportedAchievement("SECRET_BOSS", "Alt+F4", None, False, platform="steam", is_hidden=False)],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        g_upd, r_upd = sync_steam_descriptions_and_hidden(conn, data_dir=data_dir, fetcher=fake)
        assert (g_upd, r_upd) == (1, 1)
        row = conn.execute(
            "SELECT description, is_hidden, rarity_percent FROM achievements WHERE game_id = ?", (gid,)
        ).fetchone()
        assert row["description"] == "Defeat DOWNLOAD WINDOW."
        assert int(row["is_hidden"]) == 1
        assert row["rarity_percent"] == 55.2
    finally:
        conn.close()


