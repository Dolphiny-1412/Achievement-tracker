"""Command-line interface.

Commands map one-to-one onto the core modules so each can be exercised by
hand on real hardware (``processes`` exists purely to inspect what the OS
reveals, which is how game rules are written and Windows behaviour checked).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Callable, Sequence

from . import __version__
from .adapters import AdapterError, PrivacyBlockedError
from .adapters.hoyolab import sync_hoyolab_all_summaries, sync_hoyolab_zzz_summary
from .adapters.xbox import sync_xbox_account
from .adapters.psn import (
    auto_sync_psn_catalog_for_game,
    import_psn_json_file,
    refresh_psn_game_icon_urls,
    sync_psn_account,
    sync_psn_catalog_for_game,
    sync_psn_hidden_and_descriptions,
    sync_psn_rarity_for_database,
    sync_psn_trophy_groups_for_database,
)
from .adapters.retroachievements import fetch_retroachievements
from .adapters.steam import (
    auto_enrich_game_catalogs,
    fetch_steam_achievements,
    fetch_steam_schema_only,
    search_steam_app_by_title,
    sync_steam_descriptions_and_hidden,
    sync_steam_rarity_for_database,
)
from .adapters.valorant import load_valorant_state, sync_valorant_matches
from .backup import BackupError, backup_database, restore_database, write_export_json
from .credentials import KNOWN_SECRETS, CredentialError, default_credential_store, resolve_secret
from .db import SchemaTooNewError, open_database, schema_version, transaction
from .discovery import (
    ScanResult,
    find_local_steam_id,
    register_discovered,
    scan_battlenet,
    scan_epic,
    scan_folder,
    scan_gog,
    scan_riot,
    scan_steam,
    scan_ubisoft,
    scan_xbox,
    steam_library_paths,
    suggest_running_games,
)
from .game_icons import sync_game_icons
from .gog_local import GogLocalError, sync_gog_local_achievements
from .guides import GuideRateLimitError, sync_how_to_earn_for_game
from .hints import (
    HintError,
    UnknownAchievementError,
    export_hint_pack,
    get_achievement_hints,
    load_and_import_hint_pack,
    set_achievement_hint,
    set_achievement_spoiler_meta,
)
from .icons import cache_icons_for_database
from .notifications import (
    Notifier,
    UnlockNotification,
    WindowsOverlayNotifier,
    WindowsToastNotifier,
    default_notifier,
    dispatch_unlock_notifications,
)
from .paths import (
    app_root,
    default_backups_dir,
    default_data_dir,
    default_db_path,
    is_portable,
)
from .playtime import sync_psn_playtime, sync_steam_playtime
from .plugins import (
    PluginError,
    discover_plugins,
    load_enabled_plugins,
    set_plugin_enabled,
)
from .portable import PortableBuildError, build_portable_bundle, import_portable_data
from .processes import ProcessProvider, ProviderError, default_process_provider
from .registry import (
    RegistryError,
    add_alias,
    add_executable,
    add_game,
    auto_merge_duplicate_games,
    find_auto_merge_groups,
    find_duplicate_candidates,
    find_game,
    list_external_ids,
    list_games,
    list_rules,
    merge_games,
    relocate_drive,
    rename_game,
    set_external_id,
)
from .rules import Rule, RuleValidationError, load_default_rules, load_rules_file
from .sessions import SessionTracker, playtime_seconds
from .rpcs3 import RPCS3Error, discover_rpcs3_trophy_dirs, sync_rpcs3_trophy_dir
from .scoring import load_profile_score
from .shadps4 import (
    ShadPS4Error,
    default_shadps4_roots,
    discover_shadps4_trophy_xmls,
    sync_shadps4_trophy_xml,
)
from .steam_local import LocalSteamError, read_local_steam_achievements
from .timeutil import to_iso, utc_now
from .tray import (
    TrayError,
    build_startup_command,
    get_windows_startup,
    run_windows_tray,
    set_windows_startup,
)
from .unlocks import UnlockRecord, evaluate_database, list_unlocks, record_imported_achievements
from .watchers import (
    FileWatchSpec,
    LiveWatcherManager,
    WatcherConfig,
    WatcherConfigError,
    load_watcher_config,
    save_watcher_config,
    sync_file_watch_spec,
)

ProviderFactory = Callable[[], ProcessProvider]


def format_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="achievement-tracker",
        description="Local, launcher-independent game session and achievement tracker.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--db", type=Path, default=None, help="database file (default: per-user data dir)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add-game", help="register a game and how to recognise it")
    p.add_argument("name")
    p.add_argument("--process", action="append", default=[], help="process name, e.g. Game.exe (repeatable)")
    p.add_argument("--exe", action="append", default=[], help="full executable path (repeatable)")
    p.add_argument("--dir", action="append", default=[], help="install directory prefix (repeatable)")
    p.add_argument("--console", action="store_true", help="register a console-only game with no PC executable")
    p.add_argument("--external-id", action="append", default=[], help="link platform ID, e.g. steam:2622380 or psn:NPWR12345_00")
    p.add_argument("--exclude-process", action="append", default=[], help="process name that must NOT count")
    p.add_argument("--exclude-exe", action="append", default=[], help="executable path that must NOT count")
    p.add_argument("--alias", action="append", default=[], help="alternative name (repeatable)")

    p = sub.add_parser("link-game", help="link an existing game to a platform ID (steam, psn, retroachievements)")
    p.add_argument("game", help="game name or alias")
    p.add_argument("platform", help="steam | psn | retroachievements | xbox | gog | epic")
    p.add_argument("external_id", help="platform identifier (e.g. Steam AppID or PSN npCommunicationId)")

    p = sub.add_parser("add-rule", help="add a match rule to an existing game")
    p.add_argument("game", help="game name or alias")
    p.add_argument("--process")
    p.add_argument("--exe")
    p.add_argument("--dir", help="install directory prefix")
    p.add_argument("--exclude", action="store_true", help="make this an exclusion rule")

    p = sub.add_parser("rename-game", help="rename a registered game without losing history")
    p.add_argument("game", help="current game name or alias")
    p.add_argument("new_name", help="new display name")

    sub.add_parser("find-duplicates", help="find registered games with matching titles across platforms/folders")
    sub.add_parser("auto-merge-duplicates", help="automatically merge high-confidence duplicate games safely")

    p = sub.add_parser("merge-games", help="merge a duplicate game entry into a target game without losing history")
    p.add_argument("source", help="duplicate game name, alias, or numeric ID to merge FROM (will be removed)")
    p.add_argument("target", help="target game name, alias, or numeric ID to keep")

    sub.add_parser("list-games", help="list registered games, rules and playtime")

    p = sub.add_parser("scan", help="discover installed or running games offline (read-only unless --add)")
    p.add_argument("--steam", action="store_true", help="scan local Steam libraries")
    p.add_argument("--epic", action="store_true", help="scan local Epic Games manifests")
    p.add_argument("--xbox", action="store_true", help="scan local Xbox / PC Game Pass XboxGames folders")
    p.add_argument("--ubisoft", action="store_true", help="scan local Ubisoft Connect installs")
    p.add_argument("--battlenet", action="store_true", help="scan local Battle.net installs")
    p.add_argument("--gog", action="store_true", help="scan local GOG Galaxy / GOG Games installs")
    p.add_argument("--riot", action="store_true", help="scan local Riot Games installs (VALORANT, LoL, etc.)")
    p.add_argument("--folder", action="append", default=[], type=Path, help="scan a games folder (repeatable)")
    p.add_argument("--running", action="store_true", help="suggest unregistered games currently running")
    p.add_argument("--add", action="store_true", help="register discovered games into the database")
    p.add_argument("--by-folder", action="store_true", help="when adding, match by install_dir + helper exclusions")

    p = sub.add_parser("processes", help="show running processes as the tracker sees them")
    p.add_argument("--filter", default="", help="case-insensitive substring of name or path")

    p = sub.add_parser("monitor", help="watch processes and record sessions")
    p.add_argument("--interval", type=float, default=2.0, help="seconds between polls")
    p.add_argument("--grace", type=float, default=10.0, help="seconds a game may be missing before its session ends")
    p.add_argument("--once", action="store_true", help="poll once and exit")
    p.add_argument("--no-notify", action="store_true", help="disable Windows desktop unlock popup notifications")
    p.add_argument("--rules", type=Path, default=None, help="custom JSON rules file (default: built-in rules)")

    p = sub.add_parser("sessions", help="list recent sessions")
    p.add_argument("--game", help="only this game (name or alias)")
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("evaluate", help="evaluate Layer 1 achievement rules against recorded sessions")
    p.add_argument("--rules", type=Path, default=None, help="custom JSON rules file (default: built-in rules)")

    p = sub.add_parser("achievements", help="list unlocked achievements with provenance")
    p.add_argument("--game", help="only this game (name or alias)")

    sub.add_parser("status", help="show portable/installed mode, paths, and database summary")

    p = sub.add_parser("score", help="show unified profile trophy level and score breakdown by provenance")
    p.add_argument("--source", action="append", default=[], help="optional provenance filter (repeatable, e.g. platform_import, emulator)")

    p = sub.add_parser("backup", help="create a safe online SQLite backup")
    p.add_argument("--out", type=Path, default=None, help="output .db path (default: <data_dir>/backups/)")

    p = sub.add_parser("restore", help="verify and restore a SQLite backup")
    p.add_argument("backup_file", type=Path, help="path to backup .db file")
    p.add_argument("--no-safety-backup", action="store_true", help="skip pre-restore safety backup")

    p = sub.add_parser(
        "import-portable-data",
        help="safely copy your database, settings, and icons from an older Achievement Tracker folder",
    )
    p.add_argument(
        "source_folder",
        nargs="?",
        default=None,
        help="path to the older Achievement Tracker folder (opens a Windows folder picker if omitted)",
    )

    p = sub.add_parser("export", help="write a versioned JSON export of the database")
    p.add_argument("--out", type=Path, required=True, help="output .json file path")

    p = sub.add_parser("relocate-drive", help="update game paths when a removable drive changes letters")
    p.add_argument("old_drive", help="old drive letter (e.g. E) or {DRIVE}")
    p.add_argument("new_drive", help="new drive letter (e.g. F) or {DRIVE} for drive-independent matching")

    p = sub.add_parser("plugin", help="list, enable, or disable optional Layer 3 adapter plugins")
    p.add_argument("action", choices=["list", "enable", "disable"])
    p.add_argument("plugin_id", nargs="?", default=None, help="plugin id (required for enable/disable)")

    p = sub.add_parser("secret", help="manage API keys in OS credential store (never printed or committed)")
    p.add_argument("action", choices=["status", "set", "delete"])
    p.add_argument("name", nargs="?", default=None, help="e.g. steam_api_key or ra_api_key")

    p = sub.add_parser("import-steam", help="read-only import of Steam achievements (requires enabled steam plugin)")
    p.add_argument("--game", help="registered game name or alias (omit if using --all)")
    p.add_argument("--all", action="store_true", help="import unlocked Steam achievements for all Steam-linked games")
    p.add_argument("--steam-id", default=None, help="64-bit Steam ID (auto-detected from local Steam config if omitted)")
    p.add_argument("--app-id", default=None, help="Steam AppID (optional if already linked via scan --steam)")
    p.add_argument("--cache-icons", action="store_true", help="also download achievement icons into local cache")

    p = sub.add_parser("import-steam-local", help="offline keyless Steam achievement import from local Steam appcache/stats/*.bin")
    p.add_argument("--game", default=None, help="registered game name or alias")
    p.add_argument("--all", action="store_true", help="import all Steam-linked games from local Steam cache")
    p.add_argument("--steam-id", default=None, help="64-bit Steam ID or 32-bit account ID (auto-detected if omitted)")
    p.add_argument("--app-id", default=None, help="Steam AppID (optional if already linked via scan --steam)")
    p.add_argument("--cache-icons", action="store_true", help="optional: download achievement icons into local cache")

    p = sub.add_parser("sync-steam-schemas", help="fetch official Steam achievement titles, descriptions & icon URLs for linked games")
    p.add_argument("--game", help="only this game (name or alias)")
    p.add_argument("--cache-icons", action="store_true", help="also download achievement icons into local cache")

    p = sub.add_parser(
        "match-steam-catalog",
        help="opt-in: match unlinked local folder games to official Steam AppIDs and optionally fetch achievement schemas & icons",
    )
    p.add_argument("--game", help="only match this registered game (name or alias)")
    p.add_argument("--limit", type=int, default=None, help="maximum unlinked games to look up in this run")
    p.add_argument("--dry-run", action="store_true", help="print matches without linking or fetching schemas")
    p.add_argument("--sync-schemas", action="store_true", help="also fetch real Steam achievement titles, descriptions & hidden flags")
    p.add_argument("--cache-icons", action="store_true", help="also download achievement icons locally (with --sync-schemas)")

    p = sub.add_parser(
        "sync-rarity",
        help="fetch official global Steam & PSN unlock percentages (0-100%) for rarity sorting",
    )
    p.add_argument("--game", help="only this game (name or alias)")
    p.add_argument("--limit", type=int, default=None, help="maximum linked games per platform to update")

    p = sub.add_parser(
        "sync-metadata",
        help="backfill official Steam & PSN hidden-achievement flags and hidden achievement descriptions",
    )
    p.add_argument("--game", help="only this game (name or alias)")

    sub.add_parser("sync-playtime", help="sync cross-account playtime from Steam (offline + web) and PSN")

    p = sub.add_parser("import-ra", help="read-only import of RetroAchievements (requires enabled retroachievements plugin)")
    p.add_argument("--game", required=True, help="registered game name or alias")
    p.add_argument("--user", required=True, help="RetroAchievements username")
    p.add_argument("--ra-game-id", required=True, help="RetroAchievements game ID")
    p.add_argument("--cache-icons", action="store_true", help="also download badge icons into local cache")

    p = sub.add_parser("import-psn", help="read-only import of PlayStation trophies (NPSSO plugin or offline --from-json)")
    p.add_argument("--filter", default="", help="only sync PSN titles matching this text")
    p.add_argument("--game", default=None, help="attach a global PSN trophy catalog (--np-id) to this game")
    p.add_argument("--np-id", default=None, help="PSN npCommunicationId (e.g. NPWR15587_00) to fetch catalog without owning on console")
    p.add_argument("--service", default=None, help="optional PSN service (trophy2 for PS5, trophy for PS4/PS3/Vita)")
    p.add_argument("--from-json", type=Path, default=None, help="offline JSON file import (no Sony token required)")
    p.add_argument("--cache-icons", action="store_true", help="also download trophy icons into local cache")

    p = sub.add_parser("import-shadps4", help="read-only import of shadPS4 PS4 trophies and local PNG icons (e.g. Bloodborne)")
    p.add_argument("--dir", type=Path, default=None, help="shadPS4 folder or TROP.XML path (auto-checks default shadPS4 paths if omitted)")
    p.add_argument("--game", default=None, help="optional game title override when importing a single catalog")
    p.add_argument("--watch", action="store_true", help="remember --dir in watchers.json for live real-time trophy watching")

    p = sub.add_parser("import-rpcs3", help="read-only import of RPCS3 PS3 trophies (TROPCONF.SFM + TROPUSR.DAT) and local PNG icons")
    p.add_argument("--dir", type=Path, required=True, help="RPCS3 folder or dev_hdd0/home/.../trophy directory")
    p.add_argument("--game", default=None, help="optional game title override when importing a single catalog")
    p.add_argument("--watch", action="store_true", help="remember --dir in watchers.json for live real-time trophy watching")

    p = sub.add_parser("import-gog-local", help="offline keyless GOG Galaxy achievement import (read-only local SQLite cache)")
    p.add_argument("--gog-db", type=Path, default=None, help="optional path to galaxy-2.0.db (auto-detected if omitted)")
    p.add_argument("--filter", default="", help="only sync GOG games whose title contains this text")

    p = sub.add_parser("import-valorant", help="Vanguard-safe read-only VALORANT PC match stats sync via HenrikDev API")
    p.add_argument("--name", default=None, help="Riot ID game name (saved locally after first run)")
    p.add_argument("--tag", default=None, help="Riot ID tagline without # (saved locally after first run)")
    p.add_argument("--region", default=None, choices=["na", "eu", "ap", "kr", "latam", "br"], help="VALORANT region shard (default: eu)")
    p.add_argument("--size", type=int, default=10, help="recent matches to inspect (1..20, default: 10)")

    p = sub.add_parser("sync-hoyolab-zzz", help="anti-cheat-safe read-only HoYoLAB Battle Chronicle summary sync for Zenless Zone Zero")
    p.add_argument("--uid", default=None, help="optional ZZZ UID override (auto-detected from HoYoLAB cookies if omitted)")
    p.add_argument("--server", default=None, help="optional ZZZ server region (e.g. prod_gf_eu, prod_gf_us)")

    sub.add_parser("sync-hoyolab", help="anti-cheat-safe read-only HoYoLAB Battle Chronicle sync for ZZZ, Genshin Impact, and Honkai: Star Rail")

    p = sub.add_parser("import-xbox", help="read-only import of Xbox / PC Game Pass achievements via OpenXBL API key")
    p.add_argument("--limit", type=int, default=None, help="optional max number of played titles to sync")
    p.add_argument("--cache-icons", action="store_true", help="also download achievement icons into local cache")

    p = sub.add_parser("watch-file", help="manage user-configured read-only local JSON/INI achievement file watchers")
    wsub = p.add_subparsers(dest="watch_action", required=True)
    wsub.add_parser("list", help="list all configured live watchers")
    wa = wsub.add_parser("add", help="register a user-pointed json_map or ini_map achievement file watcher")
    wa.add_argument("--id", required=True, help="unique watcher id (e.g. hollow_local)")
    wa.add_argument("--game", required=True, help="registered game name or alias")
    wa.add_argument("--path", type=Path, required=True, help="path to the local JSON or INI file to watch read-only")
    wa.add_argument("--format", choices=["json_map", "ini_map", "txt_lines"], required=True)
    wa.add_argument("--sync", action="store_true", help="immediately read and record unlocks now")
    wr = wsub.add_parser("remove", help="remove a configured file watcher by id")
    wr.add_argument("--id", required=True)

    p = sub.add_parser("hints", help="progressive spoiler-free achievement hints (Tier 1 nudge -> Tier 2 direction -> Tier 3 exact)")
    hsub = p.add_subparsers(dest="hints_action", required=True)
    hs = hsub.add_parser("show", help="show spoiler-safe hints for one achievement up to --tier")
    hs.add_argument("achievement_id", type=int)
    hs.add_argument("--tier", type=int, default=1, choices=[0, 1, 2, 3], help="maximum hint tier to reveal (default: 1)")
    hset = hsub.add_parser("set", help="set a Tier 1/2/3 spoiler-free hint or missable metadata")
    hset.add_argument("achievement_id", type=int)
    hset.add_argument("--tier", type=int, choices=[1, 2, 3], default=None)
    hset.add_argument("--text", default=None, help="hint text for --tier")
    hset.add_argument("--missable", action="store_true", help="mark achievement as missable")
    hset.add_argument("--tags", default="", help="comma-separated non-spoiler tags (e.g. exploration,post_game_ok)")
    himp = hsub.add_parser("import", help="import a portable spoiler-free JSON hint pack")
    himp.add_argument("pack_file", type=Path)
    hexp = hsub.add_parser("export", help="export a game's spoiler-free hints to JSON")
    hexp.add_argument("game", help="registered game name or alias")
    hexp.add_argument("--out", type=Path, default=None, help="write JSON pack to file instead of stdout")

    p = sub.add_parser("sync-icons", help="download uncached achievement/trophy icons into local cache")
    p.add_argument("--game", help="only this game (name or alias)")
    p.add_argument("--limit", type=int, default=None, help="maximum achievement rows to process in this run")

    p = sub.add_parser("sync-game-icons", help="extract/cache local icons for all registered games (.exe, Steam cache, PSN)")
    p.add_argument("--game", help="only this game (name or alias)")
    p.add_argument("--offline", action="store_true", help="skip remote HTTPS downloads (use only local .exe and Steam cache)")
    p.add_argument("--force", action="store_true", help="re-fetch icons even if already cached")

    p = sub.add_parser("sync-guides", help="fetch PowerPyx & Steam Community achievement guides (requirements, missables, author credit)")
    p.add_argument("--game", help="only this game (name or alias)")
    p.add_argument("--steam-only", action="store_true", help="skip PowerPyx and check Steam Community guides directly")
    p.add_argument("--limit", type=int, default=15, help="maximum games to scan when --game is omitted (default: 15)")

    p = sub.add_parser("build-portable", help="build a self-contained portable Windows folder for a USB drive")
    p.add_argument("output_dir", type=Path, help="destination folder (e.g. dist\\AchievementTracker-Portable or E:\\AchievementTracker)")
    p.add_argument("--embed-python-zip", type=Path, default=None, help="optional official Windows embeddable Python zip to bundle into runtime\\")
    p.add_argument("--embed-python-sha256", default=None, help="optional expected SHA-256 hex digest for --embed-python-zip")
    p.add_argument("--include-data", action="store_true", help="include a safe online SQLite backup of your current database")
    p.add_argument("--include-icons", action="store_true", help="also copy locally cached achievement/trophy icons (requires --include-data)")
    p.add_argument("--zip", dest="make_zip", action="store_true", help="also package the bundle into a downloadable .zip + .sha256 archive")
    p.add_argument("--overwrite", action="store_true", help="allow writing into a non-empty output folder")

    p = sub.add_parser("build-installer", help="build a single-file Windows GUI Setup Wizard (AchievementTracker-Setup.exe)")
    p.add_argument("output_exe", type=Path, help="destination installer .exe (e.g. dist\\AchievementTracker-Setup.exe)")
    p.add_argument("--embed-python-zip", type=Path, required=True, help="official Windows embeddable Python zip to embed inside the installer")
    p.add_argument("--embed-python-sha256", default=None, help="optional expected SHA-256 hex digest for --embed-python-zip")
    p.add_argument("--overwrite", action="store_true", help="overwrite an existing output installer .exe")

    p = sub.add_parser("connector", help="run the loopback TCP connector server for Layer 2 mods/games")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--handshake-file", type=Path, default=None, help="optional runtime JSON file for port+token (deleted on exit)")

    p = sub.add_parser("test-notify", help="show a sample Windows desktop achievement unlock popup")
    p.add_argument("--title", default="Achievement Unlocked Preview")
    p.add_argument("--game", default="Universal Achievement Tracker")
    p.add_argument("--grade", choices=["bronze", "silver", "gold", "platinum"], default="gold")
    p.add_argument("--desc", default="Desktop unlock popups are active on this PC.")
    p.add_argument("--icon", type=Path, default=None, help="optional local PNG/JPG icon path (auto-picks a cached icon for --game if omitted)")

    p = sub.add_parser("tray", help="run dashboard + process monitor silently in the Windows system tray")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="do not open a browser tab on launch")
    p.add_argument("--browser-tab", action="store_true", help="open in a normal browser tab instead of a standalone app window")
    p.add_argument("--with-connector", action="store_true", help="also run the loopback TCP connector server")
    p.add_argument("--connector-port", type=int, default=8766)
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--grace", type=float, default=10.0)
    p.add_argument("--no-notify", action="store_true", help="disable Windows desktop unlock popup notifications")
    p.add_argument("--rules", type=Path, default=None, help="custom JSON rules file")
    p.add_argument("--wait-port", action="store_true", help=argparse.SUPPRESS)

    p = sub.add_parser("startup", help="manage per-user Start-with-Windows tray login entry (HKCU Run)")
    p.add_argument("startup_action", choices=["status", "enable", "disable"])
    p.add_argument("--port", type=int, default=8765)

    p = sub.add_parser("serve", help="open the local dashboard in a standalone app window or browser tab")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--browser-tab", action="store_true", help="open in a normal browser tab instead of a standalone app window")
    p.add_argument("--with-monitor", action="store_true", help="also run the process monitor")
    p.add_argument("--with-connector", action="store_true", help="also run the loopback TCP connector server")
    p.add_argument("--connector-port", type=int, default=8766)
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--grace", type=float, default=10.0)
    p.add_argument("--no-notify", action="store_true", help="disable Windows desktop unlock popup notifications")
    p.add_argument("--rules", type=Path, default=None, help="custom JSON rules file (default: built-in rules)")
    return parser


def main(argv: Sequence[str] | None = None, *, provider_factory: ProviderFactory | None = None) -> int:
    args = build_parser().parse_args(argv)
    db_path: Path = args.db or default_db_path()
    factory = provider_factory or default_process_provider
    handler = _COMMANDS[args.command]
    try:
        return handler(args, db_path, factory)
    except (
        RegistryError,
        ProviderError,
        RuleValidationError,
        BackupError,
        SchemaTooNewError,
        PluginError,
        PortableBuildError,
        LocalSteamError,
        GogLocalError,
        ShadPS4Error,
        RPCS3Error,
        TrayError,
        WatcherConfigError,
        HintError,
        UnknownAchievementError,
        AdapterError,
        CredentialError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


# -- command handlers ---------------------------------------------------------


def _cmd_add_game(args, db_path: Path, _factory) -> int:
    if not (args.process or args.exe or args.dir or args.console or args.external_id):
        raise RegistryError(
            "give at least one --process, --exe, --dir, --external-id, or --console"
        )
    parsed_ext: list[tuple[str, str]] = []
    for raw in args.external_id:
        if ":" not in raw:
            raise RegistryError(f"--external-id must be PLATFORM:ID (got {raw!r})")
        plat, ext = raw.split(":", 1)
        parsed_ext.append((plat, ext))
    conn = open_database(db_path)
    try:
        with transaction(conn):
            game_id = add_game(conn, args.name)
            for name in args.process:
                add_executable(conn, game_id, process_name=name)
            for path in args.exe:
                add_executable(conn, game_id, exe_path=path)
            for directory in args.dir:
                add_executable(conn, game_id, install_dir=directory)
            for name in args.exclude_process:
                add_executable(conn, game_id, process_name=name, excluded=True)
            for path in args.exclude_exe:
                add_executable(conn, game_id, exe_path=path, excluded=True)
            for alias in args.alias:
                add_alias(conn, game_id, alias)
            for plat, ext in parsed_ext:
                set_external_id(conn, game_id, plat, ext)
    finally:
        conn.close()
    print(f"added game {args.name!r} (id {game_id})")
    return 0


def _cmd_link_game(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        game = find_game(conn, args.game)
        if game is None:
            raise RegistryError(f"no game named {args.game!r}")
        set_external_id(conn, game.id, args.platform, args.external_id)
    finally:
        conn.close()
    print(f"linked {game.name!r} -> {args.platform.lower()}:{args.external_id}")
    return 0


def _cmd_add_rule(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        game = find_game(conn, args.game)
        if game is None:
            raise RegistryError(f"no game named {args.game!r}")
        add_executable(
            conn,
            game.id,
            process_name=args.process,
            exe_path=args.exe,
            install_dir=args.dir,
            excluded=args.exclude,
        )
    finally:
        conn.close()
    kind = "exclusion" if args.exclude else "match"
    print(f"added {kind} rule to {game.name!r}")
    return 0


def _cmd_rename_game(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        game = find_game(conn, args.game)
        if game is None:
            raise RegistryError(f"no game named {args.game!r}")
        rename_game(conn, game.id, args.new_name)
    finally:
        conn.close()
    print(f"renamed {game.name!r} -> {args.new_name.strip()!r}")
    return 0


def _resolve_game_arg(conn: sqlite3.Connection, ref: str) -> tuple[int, str]:
    clean = ref.strip()
    if clean.isdigit():
        row = conn.execute("SELECT id, name FROM games WHERE id = ?", (int(clean),)).fetchone()
        if row is not None:
            return int(row["id"]), str(row["name"])
    game = find_game(conn, clean)
    if game is None:
        raise RegistryError(f"no game found matching {ref!r}")
    return game.id, game.name


def _cmd_find_duplicates(_args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        groups = find_auto_merge_groups(conn)
    finally:
        conn.close()
    if not groups:
        print("no duplicate games found")
        return 0
    for grp in groups:
        parts = ", ".join(f"[{g.id}] {g.name}" for g in grp)
        print(f"duplicate group: {parts}")
    print(f"-- {len(groups)} group(s) found (use: achievement-tracker auto-merge-duplicates)")
    return 0


def _cmd_auto_merge_duplicates(_args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        res = auto_merge_duplicate_games(conn)
    finally:
        conn.close()
    if res.games_removed == 0:
        print("no duplicate games found")
        return 0
    for src_name, dst_name in res.merged_pairs:
        print(f"merged {src_name!r} -> {dst_name!r}")
    print(f"-- merged {res.games_removed} duplicate(s) across {res.groups_merged} group(s)")
    return 0


def _cmd_merge_games(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        src_id, _ = _resolve_game_arg(conn, args.source)
        dst_id, _ = _resolve_game_arg(conn, args.target)
        res = merge_games(conn, src_id, dst_id)
    finally:
        conn.close()
    print(
        f"merged [{res.source_id}] {res.source_name!r} -> [{res.target_id}] {res.target_name!r}: "
        f"{res.sessions_moved} session(s), {res.achievements_moved} achievement(s) moved "
        f"({res.achievements_deduped} deduplicated), {res.rules_moved} rule(s), "
        f"{res.external_ids_moved} external link(s)"
    )
    return 0


def _cmd_list_games(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        games = list_games(conn)
        if not games:
            print("no games registered yet (use: achievement-tracker add-game NAME --process GAME.exe)")
            return 0
        for game in games:
            print(f"[{game.id}] {game.name}  playtime {format_duration(playtime_seconds(conn, game.id))}")
            for rule in list_rules(conn, game.id):
                parts = []
                if rule.process_name:
                    parts.append(f"process={rule.process_name}")
                if rule.exe_path:
                    parts.append(f"exe={rule.exe_path}")
                if rule.install_dir:
                    parts.append(f"dir={rule.install_dir}")
                prefix = "  exclude " if rule.excluded else "  match   "
                print(prefix + " ".join(parts))
    finally:
        conn.close()
    return 0


def _cmd_scan(args, db_path: Path, factory: ProviderFactory) -> int:
    use_steam = args.steam
    use_epic = args.epic
    use_xbox = args.xbox
    use_ubisoft = args.ubisoft
    use_battlenet = args.battlenet
    use_gog = args.gog
    use_riot = args.riot
    if not (
        use_steam
        or use_epic
        or use_xbox
        or use_ubisoft
        or use_battlenet
        or use_gog
        or use_riot
        or args.folder
        or args.running
    ):
        use_steam = True
        use_epic = True
        use_xbox = True
        use_ubisoft = True
        use_battlenet = True
        use_gog = True
        use_riot = True

    if args.running:
        conn = open_database(db_path)
        try:
            roots: list[Path] = list(args.folder)
            if use_steam:
                roots.extend(lib / "steamapps" / "common" for lib in steam_library_paths())
            suggestions = suggest_running_games(conn, factory().list_processes(), search_roots=roots)
        finally:
            conn.close()
        if not suggestions:
            print("no unregistered running games detected")
            return 0
        for s in suggestions:
            print(
                f"running: {s.suggested_title}  (pid={s.pid}, exe={s.process_name}, "
                f"title_via={s.title_source})  path={s.exe_path}"
            )
        return 0

    combined = ScanResult()
    if use_steam:
        r = scan_steam()
        combined.games.extend(r.games)
        combined.skipped.extend(r.skipped)
    if use_epic:
        r = scan_epic()
        combined.games.extend(r.games)
        combined.skipped.extend(r.skipped)
    if use_xbox:
        r = scan_xbox()
        combined.games.extend(r.games)
        combined.skipped.extend(r.skipped)
    if use_ubisoft:
        r = scan_ubisoft()
        combined.games.extend(r.games)
        combined.skipped.extend(r.skipped)
    if use_battlenet:
        r = scan_battlenet()
        combined.games.extend(r.games)
        combined.skipped.extend(r.skipped)
    if use_gog:
        r = scan_gog()
        combined.games.extend(r.games)
        combined.skipped.extend(r.skipped)
    if use_riot:
        r = scan_riot()
        combined.games.extend(r.games)
        combined.skipped.extend(r.skipped)
    for folder in args.folder:
        r = scan_folder(folder)
        combined.games.extend(r.games)
        combined.skipped.extend(r.skipped)

    if not combined.games and not combined.skipped:
        print("no games found")
        return 0

    for g in combined.games:
        exe = g.primary_exe.name if g.primary_exe else "<folder only>"
        print(f"[{g.launcher}] {g.title}  ({exe}, title_via={g.title_source})  dir={g.install_dir}")
    print(f"-- {len(combined.games)} found, {len(combined.skipped)} skipped")
    for sk in combined.skipped:
        print(f"  skipped: {sk.name} ({sk.reason})")

    if args.add and combined.games:
        conn = open_database(db_path)
        try:
            summary = register_discovered(conn, combined.games, by_folder=args.by_folder)
            enrich = None
            if summary.added:
                enrich = auto_enrich_game_catalogs(
                    conn,
                    [gid for gid, _title in summary.added],
                    data_dir=db_path.parent,
                    api_key=resolve_secret("steam_api_key"),
                )
        finally:
            conn.close()
        print(
            f"registered {len(summary.added)} game(s), "
            f"{len(summary.already_registered)} already registered, "
            f"{len(summary.skipped)} skipped"
        )
        if enrich is not None and (enrich.matched_appids or enrich.definitions_imported):
            print(
                f"auto-enriched catalogs: {enrich.matched_appids} AppID(s) matched, "
                f"{enrich.definitions_imported} achievement definition(s) imported"
            )
    return 0


def _cmd_processes(args, _db_path: Path, factory: ProviderFactory) -> int:
    needle = args.filter.casefold()
    procs = factory().list_processes()
    shown = 0
    for proc in sorted(procs, key=lambda p: (p.name.casefold(), p.pid)):
        haystack = f"{proc.name} {proc.exe_path or ''}".casefold()
        if needle and needle not in haystack:
            continue
        print(f"{proc.pid:>7}  {proc.name:<32}  {proc.exe_path or '<exe path hidden>'}")
        shown += 1
    hidden = sum(1 for p in procs if p.exe_path is None)
    print(f"-- {shown} shown, {len(procs)} total, {hidden} with hidden exe path")
    return 0


def _report(conn: sqlite3.Connection, tracker: SessionTracker, result) -> None:
    names = {g.id: g.name for g in list_games(conn)}
    for game_id, session_id in result.started:
        print(f"started session {session_id}: {names.get(game_id, game_id)}", flush=True)
    for game_id, session_id in result.ended:
        print(f"ended session {session_id}: {names.get(game_id, game_id)}", flush=True)
    if result.error:
        print(f"warning: poll skipped: {result.error}", file=sys.stderr, flush=True)
    for identity, games in tracker.pending.items():
        labels = ", ".join(sorted(str(names.get(g, g)) for g in games))
        print(f"ambiguous: pid {identity[0]} matches several games ({labels}); not started", flush=True)


def _load_rules_arg(path: Path | None) -> list[Rule]:
    return load_rules_file(path) if path is not None else load_default_rules()


def _format_unlock(u: UnlockRecord) -> str:
    scope = u.game_name or "Global"
    return (
        f"[{scope}] {u.title} ({u.key})  "
        f"unlocked={u.unlocked_at}  source={u.source}  "
        f"verification={u.verification_level}  origin={u.origin}"
    )


def _sync_ended_steam_games(
    conn: sqlite3.Connection,
    ended_game_ids: Sequence[int],
    *,
    steam_reader=read_local_steam_achievements,
) -> int:
    """Offline keyless Steam cache sync triggered right after a Steam game exits."""
    if not ended_game_ids:
        return 0
    names = {g.id: g.name for g in list_games(conn)}
    total_new = 0
    for gid in dict.fromkeys(ended_game_ids):
        links = [e for e in list_external_ids(conn, game_id=gid) if e.platform == "steam"]
        if not links:
            continue
        try:
            items = steam_reader(links[0].external_id)
        except (LocalSteamError, OSError):
            continue
        if not items:
            continue
        summary = record_imported_achievements(
            conn,
            game_id=gid,
            items=items,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        if summary.newly_unlocked > 0:
            total_new += summary.newly_unlocked
            print(
                f"synced local Steam cache for {names.get(gid, gid)}: "
                f"{summary.newly_unlocked} new achievement(s)",
                flush=True,
            )
    return total_new


def _sync_ended_games_extras(
    conn: sqlite3.Connection,
    data_dir: Path,
    ended_game_ids: Sequence[int],
) -> int:
    """Catch local save files, save playtime, and optional online Steam unlocks right when a game exits."""
    if not ended_game_ids:
        return 0
    from .playtime import sync_save_playtime
    from .unlocks import sync_derived_platinums
    from .watchers import FileWatchSpec, find_achievement_files_for_game, sync_file_watch_spec

    names = {g.id: g.name for g in list_games(conn)}
    total_new = 0
    for gid in dict.fromkeys(ended_game_ids):
        gname = names.get(gid)
        if not gname:
            continue
        # 1. Auto-discovered local save achievement files (checks all standard save roots + install dir)
        try:
            for idx, (fpath, fmt) in enumerate(find_achievement_files_for_game(conn, gid)):
                spec = FileWatchSpec(id=f"auto_exit_{gid}_{idx}", game=gname, file_path=fpath, format=fmt)
                synced = sync_file_watch_spec(conn, spec)
                if synced is not None and synced[2].newly_unlocked > 0:
                    total_new += synced[2].newly_unlocked
                    print(
                        f"synced local save for {gname}: {synced[2].newly_unlocked} new achievement(s)",
                        flush=True,
                    )
        except (OSError, WatcherConfigError, UnknownGameError):
            pass
        # 2. Monotonic save-file playtime check
        try:
            sync_save_playtime(
                conn,
                game_id=gid,
                search_roots=[] if "PYTEST_CURRENT_TEST" in os.environ else None,
            )
        except OSError:
            pass
        # 2b. Elden Ring .sl2/.co2 save reader (boss/milestone/legendary flags + playtime)
        if "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                from .elden_ring_save import find_elden_ring_game_id, sync_elden_ring_saves

                if find_elden_ring_game_id(conn) == gid:
                    er_res = sync_elden_ring_saves(conn, game_id=gid)
                    if er_res is not None and er_res.newly_unlocked > 0:
                        total_new += er_res.newly_unlocked
                        print(
                            f"synced Elden Ring save for {gname}: {er_res.newly_unlocked} new achievement(s)",
                            flush=True,
                        )
            except (OSError, sqlite3.Error):
                pass
            try:
                from .game_saves import sync_known_game_saves

                for gs in sync_known_game_saves(conn, game_id=gid):
                    if gs.newly_unlocked > 0:
                        total_new += gs.newly_unlocked
                        print(
                            f"synced {gs.game_key} save for {gname}: {gs.newly_unlocked} new achievement(s)",
                            flush=True,
                        )
            except (OSError, sqlite3.Error):
                pass
        # 3. Online Steam check for this 1 exited game (catches cloud-first unlocks when API key is saved)
        if "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                api_key = resolve_secret("steam_api_key") or ""
                sid = find_local_steam_id()
                if api_key and sid:
                    links = [e for e in list_external_ids(conn, game_id=gid) if e.platform == "steam"]
                    for link in links[:1]:
                        items = fetch_steam_achievements(
                            api_key=api_key,
                            steam_id=sid,
                            app_id=link.external_id,
                            data_dir=data_dir,
                        )
                        if items:
                            s = record_imported_achievements(
                                conn,
                                game_id=gid,
                                items=items,
                                source="platform_import",
                                origin="platform_import",
                                verification_level="platform_verified",
                                adapter_id="steam",
                            )
                            if s.newly_unlocked > 0:
                                total_new += s.newly_unlocked
                                print(
                                    f"synced online Steam for {gname}: {s.newly_unlocked} new achievement(s)",
                                    flush=True,
                                )
            except (AdapterError, PluginDisabledError, OSError):
                pass
    try:
        sync_derived_platinums(conn)
    except sqlite3.Error:
        pass
    return total_new


def _background_auto_sync_worker(db_path: Path, stop: threading.Event) -> None:
    """Lightweight non-blocking background worker for startup catch-up & periodic delta syncs."""
    from .adapters.psn import sync_psn_recent_delta
    from .unlocks import sync_derived_platinums
    from .watchers import auto_discover_appid_directories, link_local_steam_appids

    data_dir = db_path.parent
    # Brief initial delay so server startup & initial browser load stay instant
    if stop.wait(5.0):
        return

    # 1. One-time startup offline catch-up: link local steam_appid.txt, auto-find save folders, read Steam .bin
    try:
        conn = open_database(db_path)
        try:
            try:
                link_local_steam_appids(conn)
            except OSError:
                pass
            try:
                wcfg = load_watcher_config(data_dir)
                if not wcfg.appid_dirs:
                    found = auto_discover_appid_directories(conn, include_unlinked=True)
                    if found:
                        save_watcher_config(
                            data_dir,
                            WatcherConfig(
                                shadps4_dirs=wcfg.shadps4_dirs,
                                rpcs3_dirs=wcfg.rpcs3_dirs,
                                appid_dirs=tuple(p for p, _cnt in found),
                                file_watchers=wcfg.file_watchers,
                                scan_install_dirs=wcfg.scan_install_dirs,
                            ),
                        )
            except (OSError, WatcherConfigError):
                pass
            # Offline local Steam .bin catch-up for all Steam-linked games (~1.5s, zero network)
            for link in list_external_ids(conn):
                if stop.is_set():
                    return
                if link.platform != "steam":
                    continue
                try:
                    items = read_local_steam_achievements(link.external_id)
                except (LocalSteamError, OSError):
                    continue
                if items:
                    record_imported_achievements(
                        conn,
                        game_id=link.game_id,
                        items=items,
                        source="platform_import",
                        origin="platform_import",
                        verification_level="platform_verified",
                        adapter_id="steam",
                    )
            try:
                from .elden_ring_save import sync_elden_ring_saves

                sync_elden_ring_saves(conn)
            except (OSError, sqlite3.Error):
                pass
            try:
                from .game_saves import sync_known_game_saves

                sync_known_game_saves(conn)
            except (OSError, sqlite3.Error):
                pass
            sync_derived_platinums(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        pass

    # 2. Periodic live console/cloud presence (every 30s) + PSN trophy delta sync (every 5 min or on console game exit)
    from .adapters.psn import fetch_psn_live_presence
    from .adapters.steam import fetch_steam_live_presence
    from .presence import RemotePlayingEntry, save_live_presence

    psn_token: str | None = None
    psn_token_at: float = 0.0
    active_remote_started: dict[tuple[str, str], str] = {}
    last_psn_title: str | None = None
    last_psn_delta_at: float = 0.0

    while not stop.is_set():
        now_mono = time.monotonic()
        enabled_plugins = load_enabled_plugins(data_dir)
        remote_entries: list[RemotePlayingEntry] = []
        psn_just_finished = False

        # 2a. Live PlayStation (PS5 / PS4 / PS3 / PS Vita) presence check (~1 tiny GET every 30s)
        npsso = resolve_secret("psn_npsso") or ""
        if npsso and "psn" in enabled_plugins:
            try:
                if psn_token is not None and (now_mono - psn_token_at) > 2700.0:
                    psn_token = None
                pres, new_tok = fetch_psn_live_presence(
                    npsso=npsso,
                    access_token=psn_token,
                    data_dir=data_dir,
                )
                if new_tok != psn_token:
                    psn_token = new_tok
                    psn_token_at = now_mono
                if pres.online and pres.title_name:
                    key = ("psn", pres.title_name.casefold())
                    started_iso = active_remote_started.get(key) or to_iso(utc_now())
                    active_remote_started[key] = started_iso
                    remote_entries.append(
                        RemotePlayingEntry(
                            source="psn",
                            title=pres.title_name,
                            device=pres.platform or "PlayStation",
                            started_at=started_iso,
                            external_id=pres.np_title_id,
                            details=pres.game_status,
                        )
                    )
                    if last_psn_title and last_psn_title.casefold() != pres.title_name.casefold():
                        psn_just_finished = True
                    last_psn_title = pres.title_name
                else:
                    if last_psn_title:
                        psn_just_finished = True
                    last_psn_title = None
            except (AdapterError, PluginDisabledError, OSError):
                psn_token = None

        # 2b. Optional Steam cloud presence (catches Steam Deck / second PC)
        steam_key = resolve_secret("steam_api_key") or ""
        if steam_key and "steam" in enabled_plugins:
            try:
                sid = find_local_steam_id()
                if sid:
                    sp = fetch_steam_live_presence(
                        api_key=steam_key,
                        steam_id=sid,
                        data_dir=data_dir,
                    )
                    if sp is not None and sp.title_name:
                        key = ("steam", sp.title_name.casefold())
                        started_iso = active_remote_started.get(key) or to_iso(utc_now())
                        active_remote_started[key] = started_iso
                        remote_entries.append(
                            RemotePlayingEntry(
                                source="steam",
                                title=sp.title_name,
                                device="Steam",
                                started_at=started_iso,
                                external_id=sp.app_id,
                            )
                        )
            except (AdapterError, PluginDisabledError, OSError):
                pass

        # Prune ended remote sessions from started_at cache and persist snapshot
        live_keys = {(e.source, e.title.casefold()) for e in remote_entries}
        for stale_k in list(active_remote_started.keys()):
            if stale_k not in live_keys:
                del active_remote_started[stale_k]
        save_live_presence(data_dir, remote_entries)

        # 2c. Lightweight PSN trophy delta sync every 5 min (or immediately when a PS5/PS4 game finishes)
        if npsso and "psn" in enabled_plugins and (
            last_psn_delta_at == 0.0 or psn_just_finished or (now_mono - last_psn_delta_at) >= 300.0
        ):
            last_psn_delta_at = now_mono
            try:
                conn = open_database(db_path)
                try:
                    res = sync_psn_recent_delta(conn, npsso=npsso, data_dir=data_dir, recent_limit=10)
                    if res.newly_unlocked > 0:
                        sync_derived_platinums(conn)
                        print(
                            f"background PSN sync: {res.newly_unlocked} new trophy/trophies across {res.games_synced} game(s)",
                            flush=True,
                        )
                finally:
                    conn.close()
            except (AdapterError, PluginDisabledError, sqlite3.Error, OSError):
                pass

        if stop.wait(30.0):
            break


def _sync_discord_rpc(
    conn: sqlite3.Connection,
    data_dir: Path,
    tracker: SessionTracker,
    state: dict[str, Any],
) -> None:
    """Best-effort update of optional local Discord Rich Presence (disabled by default)."""
    from .discord_rpc import DiscordActivity, DiscordIPCClient
    from .presence import load_live_presence
    from .settings import load_user_settings
    from .timeutil import from_iso

    now_mono = time.monotonic()
    if now_mono < float(state.get("next_check", 0.0)):
        return
    state["next_check"] = now_mono + 5.0

    us = load_user_settings(data_dir)
    want_on = bool(us.discord_rpc_enabled and us.discord_app_id)
    client: DiscordIPCClient | None = state.get("client")
    if not want_on:
        if client is not None:
            client.close()
            state["client"] = None
        return
    if client is None or client.client_id != us.discord_app_id:
        if client is not None:
            client.close()
        client = DiscordIPCClient(us.discord_app_id)
        state["client"] = client

    activity: DiscordActivity | None = None
    active_map = tracker.active_sessions
    if active_map:
        gid = next(iter(active_map.keys()))
        sid = active_map[gid]
        grow = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
        srow = conn.execute("SELECT started_at FROM sessions WHERE id = ?", (sid,)).fetchone()
        if grow is not None:
            tot = int(conn.execute("SELECT COUNT(*) FROM achievements WHERE game_id = ?", (gid,)).fetchone()[0])
            unl = int(
                conn.execute(
                    "SELECT COUNT(*) FROM achievement_unlocks u JOIN achievements a ON a.id = u.achievement_id WHERE a.game_id = ?",
                    (gid,),
                ).fetchone()[0]
            )
            epoch = None
            if srow and srow["started_at"]:
                try:
                    epoch = int(from_iso(str(srow["started_at"])).timestamp())
                except ValueError:
                    epoch = None
            activity = DiscordActivity(
                game_name=str(grow["name"]),
                device="PC",
                unlocked=unl,
                total=tot,
                started_epoch=epoch,
            )
    else:
        remotes = load_live_presence(data_dir)
        if remotes:
            rp = remotes[0]
            epoch = None
            try:
                epoch = int(from_iso(rp.started_at).timestamp())
            except ValueError:
                epoch = None
            activity = DiscordActivity(
                game_name=rp.title,
                device=rp.device,
                started_epoch=epoch,
                extra_status=rp.details,
            )
    client.set_activity(activity)


def run_monitor(
    db_path: Path,
    provider: ProcessProvider,
    *,
    interval: float,
    grace: float,
    stop: threading.Event,
    once: bool = False,
    rules: Sequence[Rule] | None = None,
    sync_steam_on_exit: bool = True,
    watcher_manager: LiveWatcherManager | None = None,
    enable_watchers: bool = True,
    notifier: Notifier | None = None,
    enable_notifications: bool = True,
) -> None:
    """Poll until ``stop`` is set. Owns its own connection (SQLite
    connections must not be shared across threads)."""
    active_rules = list(rules) if rules is not None else []
    cache_root = db_path.parent / "cache" / "icons"
    active_notifier = (
        notifier
        if notifier is not None
        else (default_notifier(data_dir=db_path.parent) if enable_notifications else None)
    )
    live_watchers = watcher_manager
    if live_watchers is None and enable_watchers:
        try:
            wcfg = load_watcher_config(db_path.parent)
        except WatcherConfigError as exc:
            print(f"warning: ignoring invalid watchers.json: {exc}", file=sys.stderr, flush=True)
            wcfg = WatcherConfig()
        live_watchers = LiveWatcherManager(
            config=wcfg,
            config_dir=db_path.parent,
            cache_root=cache_root,
        )
    conn = open_database(db_path)
    notify_cursor = to_iso(utc_now() - timedelta(milliseconds=1))
    discord_state: dict[str, Any] = {"client": None, "next_check": 0.0}
    screen_watcher = None
    screen_cfg_checked_at = 0.0
    screen_watcher_on = False
    if not once and enable_watchers and "PYTEST_CURRENT_TEST" not in os.environ:
        from .screen_watcher import LiveScreenWatcher

        screen_watcher = LiveScreenWatcher(data_dir=db_path.parent)
    bg_thread: threading.Thread | None = None
    if not once and enable_watchers and "PYTEST_CURRENT_TEST" not in os.environ:
        bg_thread = threading.Thread(
            target=_background_auto_sync_worker,
            args=(db_path, stop),
            name="bg-auto-sync",
            daemon=True,
        )
        bg_thread.start()
    try:
        tracker = SessionTracker(conn, provider, end_grace_seconds=grace)
        recovery = tracker.recover()
        if recovery.error:
            print(f"warning: recovery deferred: {recovery.error}", file=sys.stderr, flush=True)
        else:
            if recovery.adopted:
                print(f"adopted running session(s): {recovery.adopted}", flush=True)
            if recovery.interrupted:
                print(f"closed interrupted session(s): {recovery.interrupted}", flush=True)
            if active_rules:
                for unlock in evaluate_database(conn, active_rules):
                    print(f"unlocked: {_format_unlock(unlock)}", flush=True)
        while True:
            try:
                poll_result = tracker.poll()
            except sqlite3.Error as exc:
                print(f"warning: monitor DB error (reconnecting): {exc}", file=sys.stderr, flush=True)
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                try:
                    conn = open_database(db_path)
                    tracker = SessionTracker(conn, provider, end_grace_seconds=grace)
                    tracker.recover()
                except sqlite3.Error:
                    pass
                if once or stop.wait(interval):
                    break
                continue
            except Exception as exc:
                print(f"warning: monitor poll error (retrying): {exc}", file=sys.stderr, flush=True)
                if once or stop.wait(interval):
                    break
                continue

            try:
                _report(conn, tracker, poll_result)
                if active_rules and not poll_result.error and (
                    poll_result.started or poll_result.ended or tracker.active_sessions
                ):
                    for unlock in evaluate_database(conn, active_rules):
                        print(f"unlocked: {_format_unlock(unlock)}", flush=True)
            except Exception as exc:
                print(f"warning: monitor rule/report error: {exc}", file=sys.stderr, flush=True)

            started_gids = [gid for gid, _sid in poll_result.started] if (not poll_result.error and poll_result.started) else []
            if started_gids and not once and "PYTEST_CURRENT_TEST" not in os.environ:
                # If a newly launched game has 0 achievements yet, auto-load its catalog in the background
                def _enrich_started(gids: list[int]) -> None:
                    try:
                        c2 = open_database(db_path)
                        try:
                            need = [
                                g
                                for g in gids
                                if c2.execute(
                                    "SELECT 1 FROM achievements WHERE game_id = ? LIMIT 1", (g,)
                                ).fetchone()
                                is None
                            ]
                            if need:
                                auto_enrich_game_catalogs(
                                    c2,
                                    need,
                                    data_dir=db_path.parent,
                                    api_key=resolve_secret("steam_api_key"),
                                )
                        finally:
                            c2.close()
                    except (AdapterError, PluginDisabledError, sqlite3.Error, OSError):
                        pass

                threading.Thread(target=_enrich_started, args=(list(started_gids),), daemon=True).start()
            ended_gids = [gid for gid, _sid in poll_result.ended] if (not poll_result.error and poll_result.ended) else []
            watcher_got_new = False
            if live_watchers is not None and not poll_result.error:
                try:
                    active_ids = list(tracker.active_sessions.keys())
                    for hit in live_watchers.poll(
                        conn,
                        active_game_ids=active_ids,
                        force_game_ids=ended_gids,
                    ):
                        watcher_got_new = True
                        print(
                            f"live unlock [{hit.source}] {hit.game_name}: "
                            f"{hit.newly_unlocked} new achievement(s)",
                            flush=True,
                        )
                except Exception as exc:
                    print(f"warning: watcher poll error: {exc}", file=sys.stderr, flush=True)
            if screen_watcher is not None and not poll_result.error:
                try:
                    now_m = time.monotonic()
                    if now_m - screen_cfg_checked_at >= 4.0:
                        from .settings import load_user_settings

                        screen_watcher_on = bool(
                            load_user_settings(db_path.parent).screen_watcher_enabled
                        )
                        screen_cfg_checked_at = now_m
                    for shit in screen_watcher.poll(
                        conn,
                        active_game_ids=list(tracker.active_sessions.keys()),
                        enabled=screen_watcher_on,
                    ):
                        watcher_got_new = True
                        print(
                            f"live unlock [screen_watcher] {shit.game_name}: "
                            f"{shit.newly_unlocked} new achievement(s)",
                            flush=True,
                        )
                except Exception as exc:
                    print(f"warning: screen watcher error: {exc}", file=sys.stderr, flush=True)
            if watcher_got_new:
                from .unlocks import sync_derived_platinums

                try:
                    sync_derived_platinums(conn)
                except sqlite3.Error:
                    pass
            if sync_steam_on_exit and ended_gids:
                try:
                    _sync_ended_steam_games(conn, ended_gids)
                    _sync_ended_games_extras(conn, db_path.parent, ended_gids)
                    _sync_ended_valorant_if_configured(conn, db_path.parent, ended_gids)
                except Exception as exc:
                    print(f"warning: exit sync error: {exc}", file=sys.stderr, flush=True)
            if active_notifier is not None and not poll_result.error:
                try:
                    notified_n, notify_cursor = dispatch_unlock_notifications(
                        conn,
                        since_iso=notify_cursor,
                        notifier=active_notifier,
                        cache_root=cache_root,
                    )
                    if notified_n > 0 and screen_watcher is not None:
                        screen_watcher.suppress_briefly(6.0)
                except Exception as exc:
                    print(f"warning: notification dispatch error: {exc}", file=sys.stderr, flush=True)
            if not once and "PYTEST_CURRENT_TEST" not in os.environ:
                try:
                    _sync_discord_rpc(conn, db_path.parent, tracker, discord_state)
                except Exception:
                    pass
            if once or stop.wait(interval):
                break
    finally:
        if screen_watcher is not None:
            try:
                screen_watcher.stop()
            except Exception:
                pass
        if discord_state.get("client") is not None:
            try:
                discord_state["client"].close()
            except Exception:
                pass
        conn.close()


def _cmd_monitor(args, db_path: Path, factory: ProviderFactory) -> int:
    if args.interval <= 0:
        raise ValueError("--interval must be > 0")
    rules = _load_rules_arg(args.rules) if args.rules is not None else None
    provider = factory()
    stop = threading.Event()
    if not args.once:
        print(f"monitoring (database: {db_path}); press Ctrl+C to stop", flush=True)
    try:
        run_monitor(
            db_path,
            provider,
            interval=args.interval,
            grace=args.grace,
            stop=stop,
            once=args.once,
            rules=rules,
            enable_notifications=not args.no_notify,
        )
    except KeyboardInterrupt:
        print("stopped")
    return 0


def _cmd_test_notify(args, db_path: Path, _factory) -> int:
    icon_file: Path | None = args.icon
    if icon_file is None and db_path.is_file() and args.game:
        conn = open_database(db_path)
        try:
            g = find_game(conn, args.game)
            if g is not None:
                row = conn.execute(
                    """
                    SELECT icon_path FROM achievements
                    WHERE game_id = ? AND icon_path IS NOT NULL
                    ORDER BY CASE WHEN lower(coalesce(grade, '')) = ? THEN 0 ELSE 1 END, id
                    LIMIT 1
                    """,
                    (g.id, (args.grade or "").lower()),
                ).fetchone()
                if row and row["icon_path"]:
                    cand = _icons_dir_for_db(db_path) / str(row["icon_path"])
                    if cand.is_file():
                        icon_file = cand
        finally:
            conn.close()
    notifier = WindowsOverlayNotifier(async_dispatch=False, data_dir=db_path.parent)
    ok = notifier.notify(
        UnlockNotification(
            title=args.title,
            game_name=args.game,
            description=args.desc,
            source="tracker_auto",
            grade=args.grade,
            icon_file=icon_file,
        )
    )
    if ok:
        print(f"showed desktop overlay notification: [{args.game}] {args.title} ({args.grade})")
        return 0
    print("desktop overlay notification unavailable on this platform or session", file=sys.stderr)
    return 1


def _cmd_sessions(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        sql = """
            SELECT s.id, g.name, s.started_at, s.ended_at, s.last_seen_at, s.end_reason
            FROM sessions s JOIN games g ON g.id = s.game_id
        """
        params: list = []
        if args.game:
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            sql += " WHERE s.game_id = ?"
            params.append(game.id)
        sql += " ORDER BY s.started_at DESC, s.id DESC LIMIT ?"
        params.append(max(1, args.limit))
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    if not rows:
        print("no sessions recorded yet")
        return 0
    for r in rows:
        status = r["end_reason"] if r["ended_at"] else "PLAYING"
        end = r["ended_at"] or r["last_seen_at"] or "-"
        print(f"[{r['id']}] {r['name']:<28} {r['started_at']} -> {end}  ({status})")
    return 0


def _cmd_evaluate(args, db_path: Path, _factory) -> int:
    rules = _load_rules_arg(args.rules)
    conn = open_database(db_path)
    try:
        unlocked = evaluate_database(conn, rules)
    finally:
        conn.close()
    if not unlocked:
        print("no new achievements unlocked")
        return 0
    for u in unlocked:
        print(f"unlocked: {_format_unlock(u)}")
    return 0


def _cmd_achievements(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        game_id = None
        if args.game:
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            game_id = game.id
        unlocks = list_unlocks(conn, game_id=game_id)
    finally:
        conn.close()
    if not unlocks:
        print("no achievements unlocked yet")
        return 0
    for u in unlocks:
        print(_format_unlock(u))
    return 0


def _cmd_status(args, db_path: Path, _factory) -> int:
    mode = "portable" if is_portable() else "installed"
    print(f"mode:       {mode}")
    print(f"app_dir:    {app_root()}")
    print(f"data_dir:   {default_data_dir()}")
    print(f"db_path:    {db_path}")
    if db_path.is_file():
        conn = open_database(db_path)
        try:
            ver = schema_version(conn)
            games_n = conn.execute("SELECT count(*) FROM games").fetchone()[0]
            sessions_n = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
            unlocks_n = conn.execute("SELECT count(*) FROM achievement_unlocks").fetchone()[0]
        finally:
            conn.close()
        print(f"schema:     v{ver}")
        print(f"counts:     {games_n} games, {sessions_n} sessions, {unlocks_n} unlocks")
    else:
        print("database:   not created yet")
    return 0


def _cmd_backup(args, db_path: Path, _factory) -> int:
    if args.out is not None:
        dest = args.out
    else:
        stamp = utc_now().strftime("%Y%m%d-%H%M%S")
        dest = default_backups_dir() / f"tracker-{stamp}.db"
    res = backup_database(db_path, dest)
    print(f"backup written: {res.destination} ({res.size_bytes} bytes, schema v{res.schema_version})")
    return 0


def _cmd_restore(args, db_path: Path, _factory) -> int:
    res = restore_database(
        args.backup_file, db_path, safety_backup=not args.no_safety_backup
    )
    if res.safety_backup is not None:
        print(f"safety backup:  {res.safety_backup}")
    print(f"restored:       {res.target} (schema v{res.schema_version})")
    return 0


def _cmd_export(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        out = write_export_json(conn, args.out)
    finally:
        conn.close()
    print(f"exported JSON:  {out}")
    return 0


def _cmd_relocate_drive(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        count = relocate_drive(conn, args.old_drive, args.new_drive)
    finally:
        conn.close()
    print(f"updated {count} rule(s) ({args.old_drive} -> {args.new_drive})")
    return 0


def _cmd_plugin(args, _db_path: Path, _factory) -> int:
    data_dir = default_data_dir()
    plugins = discover_plugins(data_dir / "plugins")
    enabled = load_enabled_plugins(data_dir)
    if args.action == "list":
        for pid, m in sorted(plugins.items()):
            state = "enabled " if pid in enabled else "disabled"
            perms = ", ".join(sorted(m.permissions)) or "none"
            print(f"[{state}] {pid:<20} {m.name}  (trust={m.trust}, source={m.source}, permissions={perms})")
        return 0
    if not args.plugin_id:
        raise ValueError(f"plugin {args.action} requires a plugin_id")
    if args.plugin_id not in plugins:
        raise PluginError(f"unknown plugin {args.plugin_id!r}")
    set_plugin_enabled(data_dir, args.plugin_id, enabled=(args.action == "enable"))
    print(f"plugin {args.plugin_id!r} {args.action}d")
    return 0


def _validate_secret_shape(name: str, raw: str) -> str:
    """Sanity-check known API key shapes without ever echoing the secret."""
    val = raw.strip()
    if name == "psn_npsso":
        from .adapters.psn import _extract_npsso

        val = _extract_npsso(val)
        if len(val) != 64 or not val.isalnum():
            raise ValueError(
                f"psn_npsso should be 64 letters/digits (got {len(val)} chars); "
                "copy ONLY the npsso token from ca.account.sony.com/api/v1/ssocookie"
            )
    elif name == "steam_api_key":
        if len(val) != 32 or not all(c in "0123456789abcdefABCDEF" for c in val):
            raise ValueError(
                f"steam_api_key should be 32 hex characters (got {len(val)} chars); "
                "copy ONLY the Key value from steamcommunity.com/dev/apikey (no 'Key:' label or URL)"
            )
    return val


def _cmd_secret(args, _db_path: Path, _factory) -> int:
    store = default_credential_store()
    if args.action == "status":
        for name, env_var in sorted(KNOWN_SECRETS.items()):
            found = resolve_secret(name, store=store) is not None
            print(f"{name:<18} {'configured' if found else 'not set'}  (env: {env_var})")
        return 0
    if not args.name:
        raise ValueError(f"secret {args.action} requires a secret name (e.g. steam_api_key)")
    if args.action == "set":
        val = getpass.getpass(f"Enter secret for {args.name} (input hidden): ").strip()
        if not val:
            raise ValueError("secret must not be empty")
        val = _validate_secret_shape(args.name, val)
        store.set(args.name, val)
        print(f"saved {args.name!r} to OS credential store ({len(val)} chars)")
        return 0
    removed = store.delete(args.name)
    print(f"deleted {args.name!r}" if removed else f"{args.name!r} was not stored")
    return 0


def _icons_dir_for_db(db_path: Path) -> Path:
    return db_path.parent / "cache" / "icons"


def _cmd_import_steam(args, db_path: Path, _factory) -> int:
    if not args.all and not args.game:
        raise ValueError("pass --game NAME or --all")
    steam_id = args.steam_id or find_local_steam_id()
    if not steam_id:
        raise ValueError("could not auto-detect Steam ID from local Steam config; pass --steam-id 7656119...")
    api_key = resolve_secret("steam_api_key") or ""
    conn = open_database(db_path)
    try:
        targets: list[tuple[int, str, str]] = []
        if args.all:
            names_by_id = {g.id: g.name for g in list_games(conn)}
            for link in list_external_ids(conn):
                if link.platform == "steam" and link.game_id in names_by_id:
                    targets.append((link.game_id, names_by_id[link.game_id], link.external_id))
            if not targets:
                print("no games linked to a Steam AppID yet (run: scan --steam --add --by-folder)")
                return 0
        else:
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            app_id = args.app_id
            if not app_id:
                steam_links = [e for e in list_external_ids(conn, game_id=game.id) if e.platform == "steam"]
                if not steam_links:
                    raise RegistryError(
                        f"{game.name!r} has no linked Steam AppID; pass --app-id or run scan --steam --add"
                    )
                app_id = steam_links[0].external_id
            targets.append((game.id, game.name, str(app_id)))

        total_defs = total_new = total_already = synced_games = catalog_only_games = skipped_games = 0
        for gid, gname, aid in targets:
            is_catalog_only = False
            try:
                items = fetch_steam_achievements(
                    api_key=api_key,
                    steam_id=steam_id,
                    app_id=aid,
                    data_dir=default_data_dir(),
                )
            except PrivacyBlockedError:
                if not args.all:
                    raise
                # Steam returns per-game HTTP 403 ("Profile is not public") for
                # family-shared, unowned, or individually hidden games even when
                # the profile is Public. Keep going and fall back to schema-only.
                try:
                    items = fetch_steam_schema_only(
                        api_key=api_key,
                        app_id=aid,
                        data_dir=default_data_dir(),
                    )
                except AdapterError:
                    skipped_games += 1
                    continue
                if not items:
                    skipped_games += 1
                    continue
                is_catalog_only = True
            except AdapterError as exc:
                if args.all and "rejected the api key" not in str(exc).lower():
                    skipped_games += 1
                    continue
                raise
            set_external_id(conn, gid, "steam", aid)
            summary = record_imported_achievements(
                conn,
                game_id=gid,
                items=items,
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="steam",
            )
            if is_catalog_only:
                catalog_only_games += 1
            else:
                synced_games += 1
            total_defs += summary.definitions_seen
            total_new += summary.newly_unlocked
            total_already += summary.already_unlocked

        icon_summary = (
            cache_icons_for_database(
                conn,
                cache_dir=_icons_dir_for_db(db_path),
                game_id=None if args.all else targets[0][0],
                platform="steam",
            )
            if args.cache_icons
            else None
        )
    finally:
        conn.close()

    if args.all:
        parts = [f"{synced_games} synced"]
        if catalog_only_games:
            parts.append(f"{catalog_only_games} private/unowned (catalog only)")
        if skipped_games:
            parts.append(f"{skipped_games} without Steam achievements")
        print(
            f"Steam import ({', '.join(parts)}): "
            f"{total_defs} definitions, {total_new} newly unlocked, {total_already} already unlocked"
        )
    else:
        print(
            f"Steam import for {targets[0][1]!r}: {total_defs} achievements seen, "
            f"{total_new} newly unlocked, {total_already} already unlocked"
        )
    if icon_summary is not None:
        print(
            f"icons cached: {icon_summary.downloaded} downloaded, "
            f"{icon_summary.already_cached} already cached, {icon_summary.failed} failed"
        )
        if icon_summary.sample_error:
            print(f"  sample icon error: {icon_summary.sample_error}")
    return 0


def _cmd_import_steam_local(args, db_path: Path, _factory) -> int:
    if not args.all and not args.game:
        raise ValueError("pass --game NAME or --all")
    conn = open_database(db_path)
    try:
        targets: list[tuple[int, str, str]] = []
        if args.all:
            names_by_id = {g.id: g.name for g in list_games(conn)}
            for link in list_external_ids(conn):
                if link.platform == "steam" and link.game_id in names_by_id:
                    targets.append((link.game_id, names_by_id[link.game_id], link.external_id))
            if not targets:
                print("no games linked to a Steam AppID yet (run: scan --steam --add --by-folder)")
                return 0
        else:
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            app_id = args.app_id
            if not app_id:
                steam_links = [e for e in list_external_ids(conn, game_id=game.id) if e.platform == "steam"]
                if not steam_links:
                    raise RegistryError(
                        f"{game.name!r} has no linked Steam AppID; pass --app-id or run scan --steam --add"
                    )
                app_id = steam_links[0].external_id
            targets.append((game.id, game.name, str(app_id)))

        total_defs = total_new = total_already = synced_games = missing_cache = 0
        for gid, gname, aid in targets:
            items = read_local_steam_achievements(aid, steam_id=args.steam_id)
            if not items:
                missing_cache += 1
                continue
            set_external_id(conn, gid, "steam", aid)
            summary = record_imported_achievements(
                conn,
                game_id=gid,
                items=items,
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="steam",
            )
            synced_games += 1
            total_defs += summary.definitions_seen
            total_new += summary.newly_unlocked
            total_already += summary.already_unlocked

        icon_summary = (
            cache_icons_for_database(
                conn,
                cache_dir=_icons_dir_for_db(db_path),
                game_id=None if args.all else targets[0][0],
                platform="steam",
            )
            if args.cache_icons
            else None
        )
    finally:
        conn.close()

    if args.all:
        print(
            f"Local Steam cache import ({synced_games} synced, {missing_cache} without local cache): "
            f"{total_defs} definitions, {total_new} newly unlocked, {total_already} already unlocked"
        )
    else:
        print(
            f"Local Steam cache import for {targets[0][1]!r}: {total_defs} achievements seen, "
            f"{total_new} newly unlocked, {total_already} already unlocked"
        )
    if icon_summary is not None:
        print(
            f"icons cached: {icon_summary.downloaded} downloaded, "
            f"{icon_summary.already_cached} already cached, {icon_summary.failed} failed"
        )
        if icon_summary.sample_error:
            print(f"  sample icon error: {icon_summary.sample_error}")
    return 0


def _cmd_sync_steam_schemas(args, db_path: Path, _factory) -> int:
    api_key = resolve_secret("steam_api_key") or ""
    conn = open_database(db_path)
    try:
        target_gid = None
        if args.game:
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            target_gid = game.id
        links = [e for e in list_external_ids(conn, game_id=target_gid) if e.platform == "steam"]
        if not links:
            print("no games linked to a Steam AppID yet (run: scan --steam --add --by-folder or link-game)")
            return 0
        total_defs = 0
        games_done = 0
        for link in links:
            items = fetch_steam_schema_only(
                api_key=api_key, app_id=link.external_id, data_dir=default_data_dir()
            )
            if items:
                res = record_imported_achievements(
                    conn,
                    game_id=link.game_id,
                    items=items,
                    source="platform_import",
                    origin="platform_import",
                    verification_level="platform_verified",
                    adapter_id="steam",
                )
                total_defs += res.definitions_seen
                games_done += 1
        icon_summary = (
            cache_icons_for_database(
                conn, cache_dir=_icons_dir_for_db(db_path), game_id=target_gid, platform="steam"
            )
            if args.cache_icons
            else None
        )
    finally:
        conn.close()
    print(f"synced Steam schemas: {total_defs} achievement definition(s) across {games_done} game(s)")
    if icon_summary is not None:
        print(
            f"icons cached: {icon_summary.downloaded} downloaded, "
            f"{icon_summary.already_cached} already cached, {icon_summary.failed} failed"
        )
    return 0


def _cmd_import_ra(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        game = find_game(conn, args.game)
        if game is None:
            raise RegistryError(f"no game named {args.game!r}")
        api_key = resolve_secret("ra_api_key") or ""
        items = fetch_retroachievements(
            api_key=api_key,
            username=args.user,
            ra_game_id=args.ra_game_id,
            data_dir=default_data_dir(),
        )
        set_external_id(conn, game.id, "retroachievements", str(args.ra_game_id))
        summary = record_imported_achievements(
            conn,
            game_id=game.id,
            items=items,
            source="emulator",
            origin="emulator",
            verification_level="platform_verified",
            adapter_id="retroachievements",
        )
        icon_summary = (
            cache_icons_for_database(conn, cache_dir=_icons_dir_for_db(db_path), game_id=game.id)
            if args.cache_icons
            else None
        )
    finally:
        conn.close()
    print(
        f"RetroAchievements import for {game.name!r}: {summary.definitions_seen} achievements seen, "
        f"{summary.newly_unlocked} newly unlocked, {summary.already_unlocked} already unlocked"
    )
    if icon_summary is not None:
        print(
            f"icons cached: {icon_summary.downloaded} downloaded, "
            f"{icon_summary.already_cached} already cached, {icon_summary.failed} failed"
        )
    return 0


def _cmd_import_psn(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        if args.np_id or args.game:
            if not args.game:
                raise RegistryError("--np-id requires --game <name>")
            target = find_game(conn, args.game)
            if target is None:
                raise RegistryError(f"no game named {args.game!r}")
            npsso = resolve_secret("psn_npsso") or ""
            np_id, svc, defs_seen = auto_sync_psn_catalog_for_game(
                conn,
                game_id=target.id,
                game_name=target.name,
                npsso=npsso,
                data_dir=db_path.parent,
                np_communication_id=args.np_id,
                np_service_name=args.service,
            )
            if np_id is None:
                print(
                    f"PSN catalog not matched automatically for {target.name!r} "
                    "(pass --np-id NPWRxxxxx_00 or add a public lookup PSN handle in Manage & Sync)"
                )
                return 0
            icon_summary = (
                cache_icons_for_database(
                    conn,
                    cache_dir=_icons_dir_for_db(db_path),
                    game_id=target.id,
                    platform="psn",
                )
                if args.cache_icons
                else None
            )
            print(f"PSN catalog linked: {target.name} -> psn:{np_id} ({svc}), {defs_seen} trophies imported")
            if icon_summary is not None:
                print(
                    f"icons cached: {icon_summary.downloaded} downloaded, "
                    f"{icon_summary.already_cached} already cached, {icon_summary.failed} failed"
                )
            return 0
        if args.from_json is not None:
            summary = import_psn_json_file(conn, args.from_json)
        else:
            npsso = resolve_secret("psn_npsso") or ""
            summary = sync_psn_account(
                conn,
                npsso=npsso,
                data_dir=db_path.parent,
                title_filter=args.filter,
            )
        icon_summary = (
            cache_icons_for_database(conn, cache_dir=_icons_dir_for_db(db_path), platform="psn")
            if args.cache_icons
            else None
        )
    finally:
        conn.close()
    print(
        f"PSN import: {summary.games_synced} game(s) ({summary.games_linked_existing} linked to existing, "
        f"{summary.games_created} new console-only), {summary.trophies_seen} trophies seen, "
        f"{summary.newly_unlocked} newly unlocked, {summary.already_unlocked} already unlocked"
    )
    if icon_summary is not None:
        print(
            f"icons cached: {icon_summary.downloaded} downloaded, "
            f"{icon_summary.already_cached} already cached, {icon_summary.failed} failed"
        )
    return 0


def _cmd_sync_icons(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        gid = None
        if args.game:
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            gid = game.id
        def _progress(done: int, total: int, dl: int, already: int, failed: int) -> None:
            print(
                f"  [{done}/{total}] {dl} downloaded, {already} already cached, {failed} failed",
                flush=True,
            )

        summary = cache_icons_for_database(
            conn,
            cache_dir=_icons_dir_for_db(db_path),
            game_id=gid,
            limit=args.limit,
            progress=_progress,
        )
    finally:
        conn.close()
    print(
        f"icons cached ({_icons_dir_for_db(db_path)}): {summary.downloaded} downloaded, "
        f"{summary.already_cached} already cached, {summary.failed} failed"
    )
    if summary.sample_error:
        print(f"  sample icon error: {summary.sample_error}")
    return 0


def _cmd_sync_game_icons(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        gid = None
        if args.game:
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            gid = game.id
        if not args.offline:
            npsso = resolve_secret("psn_npsso") or ""
            if npsso:
                try:
                    refresh_psn_game_icon_urls(conn, npsso=npsso, data_dir=db_path.parent)
                except (AdapterError, PluginDisabledError):
                    pass
        summary = sync_game_icons(
            conn,
            cache_dir=_icons_dir_for_db(db_path),
            game_id=gid,
            download_remote=not args.offline,
            force=bool(args.force),
        )
    finally:
        conn.close()
    total_new = (
        summary.extracted_exe
        + summary.from_steam_cache
        + summary.downloaded
        + summary.from_trophy_fallback
    )
    print(
        f"game icons synced ({total_new} new, {summary.already_set} already set, {summary.failed} without icon): "
        f"exe={summary.extracted_exe}, steam_cache={summary.from_steam_cache}, "
        f"downloaded={summary.downloaded}, trophy_fallback={summary.from_trophy_fallback}"
    )
    return 0


def _cmd_build_portable(args, db_path: Path, _factory) -> int:
    if args.include_icons and not args.include_data:
        raise ValueError("--include-icons requires --include-data")
    summary = build_portable_bundle(
        args.output_dir,
        python_embed_zip=args.embed_python_zip,
        python_embed_sha256=args.embed_python_sha256,
        include_db_path=db_path if args.include_data else None,
        include_icons=args.include_icons,
        make_zip=args.make_zip,
        overwrite=args.overwrite,
    )
    print(f"built portable bundle: {summary.output_dir}")
    print(f"  embedded Python : {'yes (runtime\\python.exe)' if summary.embedded_python else 'no (uses system Python)'}")
    print(f"  database backup : {'copied via online backup API' if summary.database_copied else 'fresh empty data\\ folder'}")
    if summary.database_copied:
        print(f"  cached icons    : {summary.icons_copied}")
    if summary.zip_path is not None:
        print(f"  release zip     : {summary.zip_path}")
        print(f"  zip sha256      : {summary.zip_sha256}")
    print("  launch with     : AchievementTracker.exe (or Launch Achievement Tracker.bat)")
    return 0


def _cmd_build_installer(args, _db_path: Path, _factory) -> int:
    from .installer import InstallerBuildError, build_windows_installer

    try:
        summary = build_windows_installer(
            args.output_exe,
            python_embed_zip=args.embed_python_zip,
            python_embed_sha256=args.embed_python_sha256,
            overwrite=args.overwrite,
        )
    except InstallerBuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    mb = summary.size_bytes / (1024 * 1024)
    print(f"built Windows installer: {summary.installer_exe}")
    print(f"  version         : v{summary.version}")
    print(f"  size            : {mb:.2f} MB")
    print(f"  sha256          : {summary.sha256}")
    return 0


def _cmd_connector(args, db_path: Path, _factory) -> int:
    from .connector import make_connector_server

    open_database(db_path).close()
    srv = make_connector_server(db_path, port=args.port)
    port = srv.server_address[1]
    handshake_path: Path | None = None
    if args.handshake_file is not None:
        handshake_path = srv.write_handshake_file(args.handshake_file)
    print(f"connector listening on 127.0.0.1:{port}  (database: {db_path})", flush=True)
    print(f"session token: {srv.token}", flush=True)
    print("press Ctrl+C to stop", flush=True)
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("stopping")
    finally:
        srv.server_close()
        if handshake_path is not None:
            handshake_path.unlink(missing_ok=True)
    return 0


def _cmd_serve(args, db_path: Path, factory: ProviderFactory) -> int:
    from .server import make_server  # imported lazily: only needed here

    rules = _load_rules_arg(args.rules) if (args.with_monitor and args.rules is not None) else None
    open_database(db_path).close()  # create/migrate before anything reads it
    try:
        server = make_server(db_path, port=args.port)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10048 or exc.errno in (48, 98, 10048):
            print(
                f"Achievement Tracker is already running on http://127.0.0.1:{args.port}/ "
                "(check your Windows System Tray or another terminal window and quit it first, "
                "or pass --port <number>).",
                file=sys.stderr,
            )
            return 1
        raise
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    stop = threading.Event()
    monitor_thread = None
    connector_srv = None
    connector_thread = None
    handshake_path: Path | None = None
    if args.with_monitor:
        provider = factory()
        monitor_thread = threading.Thread(
            target=run_monitor,
            args=(db_path, provider),
            kwargs={
                "interval": args.interval,
                "grace": args.grace,
                "stop": stop,
                "rules": rules,
                "enable_notifications": not args.no_notify,
            },
            name="monitor",
            daemon=True,
        )
        monitor_thread.start()
    if args.with_connector:
        from .connector import make_connector_server

        connector_srv = make_connector_server(db_path, port=args.connector_port)
        connector_thread = threading.Thread(
            target=connector_srv.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="connector",
            daemon=True,
        )
        connector_thread.start()
        cport = connector_srv.server_address[1]
        server.connector_port = cport
        handshake_path = connector_srv.write_handshake_file(
            db_path.parent / "runtime-connector.json"
        )
        print(f"connector at 127.0.0.1:{cport}  (handshake: {handshake_path})", flush=True)
    print(f"dashboard at {url}  (database: {db_path}); press Ctrl+C to stop", flush=True)
    if not args.no_browser:
        from .browser_auth import open_dashboard_window
        from .settings import load_user_settings

        want_app = not getattr(args, "browser_tab", False) and (
            load_user_settings(db_path.parent).launch_mode == "app"
        )
        open_dashboard_window(url, app_window=want_app)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("stopping")
    finally:
        stop.set()
        server.server_close()
        if connector_srv is not None:
            connector_srv.shutdown()
            connector_srv.server_close()
        if handshake_path is not None:
            handshake_path.unlink(missing_ok=True)
        if connector_thread is not None:
            connector_thread.join(timeout=5)
        if monitor_thread is not None:
            monitor_thread.join(timeout=5)
    return 0


def _cmd_import_shadps4(args, db_path: Path, _factory) -> int:
    roots = [args.dir] if args.dir is not None else default_shadps4_roots()
    xmls = discover_shadps4_trophy_xmls(roots)
    if args.watch and args.dir is not None:
        cfg = load_watcher_config(db_path.parent)
        resolved = args.dir.resolve()
        existing = [p for p in cfg.shadps4_dirs if p.resolve() != resolved]
        existing.append(resolved)
        save_watcher_config(
            db_path.parent,
            WatcherConfig(
                shadps4_dirs=tuple(existing),
                rpcs3_dirs=cfg.rpcs3_dirs,
                file_watchers=cfg.file_watchers,
            ),
        )
        print(f"saved shadPS4 watch folder: {resolved}")
    if not xmls:
        print("no shadPS4 TROP.XML files found")
        return 0
    conn = open_database(db_path)
    try:
        cache_root = db_path.parent / "cache" / "icons"
        for xml_path in xmls:
            override = args.game if len(xmls) == 1 else None
            res = sync_shadps4_trophy_xml(
                conn, xml_path, game_name_override=override, cache_root=cache_root
            )
            print(
                f"shadPS4 [{res.title_id}] {res.game_name}: "
                f"{res.summary.definitions_seen} trophies, "
                f"{res.summary.newly_unlocked} newly unlocked, "
                f"{res.icons_cached} local icon(s) cached"
            )
    finally:
        conn.close()
    return 0


def _cmd_hints(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        action = args.hints_action
        if action == "show":
            view = get_achievement_hints(conn, args.achievement_id, max_tier=args.tier)
            print(
                f"achievement #{view.achievement_id} ({view.key})  "
                f"hidden={view.is_hidden}  missable={view.missable}  "
                f"tags={','.join(view.hint_tags) or '-'}  "
                f"available_tiers={list(view.available_tiers)}"
            )
            if not view.hints:
                print("  (no hints revealed at this tier)")
            for h in view.hints:
                print(f"  [Tier {h.tier} - {h.label}] ({h.source}) {h.text}")
            return 0
        if action == "set":
            tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else None
            if args.missable or tags is not None:
                set_achievement_spoiler_meta(
                    conn,
                    args.achievement_id,
                    missable=True if args.missable else None,
                    hint_tags=tags,
                )
            if args.tier is not None or args.text is not None:
                if args.tier is None or not args.text:
                    raise HintError("give both --tier and --text to save a hint")
                entry = set_achievement_hint(
                    conn, args.achievement_id, tier=args.tier, hint_text=args.text
                )
                print(f"saved Tier {entry.tier} hint for achievement #{args.achievement_id}")
            else:
                print(f"updated spoiler-free metadata for achievement #{args.achievement_id}")
            return 0
        if action == "import":
            res = load_and_import_hint_pack(conn, args.pack_file)
            print(
                f"imported hint pack for {res.game_name!r}: "
                f"{res.achievements_matched} matched, {res.achievements_unmatched} unmatched, "
                f"{res.hints_written} hint(s) written"
            )
            return 0
        if action == "export":
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            pack = export_hint_pack(conn, game.id)
            rendered = json.dumps(pack, indent=2) + "\n"
            if args.out is not None:
                args.out.write_text(rendered, encoding="utf-8")
                print(f"exported hint pack for {game.name!r} to {args.out}")
            else:
                print(rendered, end="")
            return 0
    finally:
        conn.close()
    return 0


def _cmd_import_rpcs3(args, db_path: Path, _factory) -> int:
    tdirs = discover_rpcs3_trophy_dirs([args.dir])
    if args.watch:
        cfg = load_watcher_config(db_path.parent)
        resolved = args.dir.resolve()
        existing = [p for p in cfg.rpcs3_dirs if p.resolve() != resolved]
        existing.append(resolved)
        save_watcher_config(
            db_path.parent,
            WatcherConfig(
                shadps4_dirs=cfg.shadps4_dirs,
                rpcs3_dirs=tuple(existing),
                appid_dirs=cfg.appid_dirs,
                file_watchers=cfg.file_watchers,
            ),
        )
        print(f"saved RPCS3 watch folder: {resolved}")
    if not tdirs:
        print("no RPCS3 TROPCONF.SFM directories found")
        return 0
    conn = open_database(db_path)
    try:
        cache_root = db_path.parent / "cache" / "icons"
        for tdir in tdirs:
            override = args.game if len(tdirs) == 1 else None
            res = sync_rpcs3_trophy_dir(
                conn, tdir, game_name_override=override, cache_root=cache_root
            )
            print(
                f"RPCS3 [{res.np_comm_id}] {res.game_name}: "
                f"{res.summary.definitions_seen} trophies, "
                f"{res.summary.newly_unlocked} newly unlocked, "
                f"{res.icons_cached} local icon(s) cached"
            )
    finally:
        conn.close()
    return 0


def _cmd_watch_file(args, db_path: Path, _factory) -> int:
    cfg = load_watcher_config(db_path.parent)
    if args.watch_action == "list":
        print(f"shadPS4 watch dirs : {len(cfg.shadps4_dirs)}")
        for p in cfg.shadps4_dirs:
            print(f"  shadps4  {p}")
        print(f"RPCS3 watch dirs   : {len(cfg.rpcs3_dirs)}")
        for p in cfg.rpcs3_dirs:
            print(f"  rpcs3    {p}")
        print(f"AppID watch dirs   : {len(cfg.appid_dirs)}")
        for p in cfg.appid_dirs:
            print(f"  appid    {p}")
        print(f"file watchers      : {len(cfg.file_watchers)}")
        for fw in cfg.file_watchers:
            print(f"  {fw.id:<18} [{fw.format}]  game={fw.game!r}  file={fw.file_path}")
        return 0

    if args.watch_action == "remove":
        remaining = tuple(fw for fw in cfg.file_watchers if fw.id != args.id)
        if len(remaining) == len(cfg.file_watchers):
            raise WatcherConfigError(f"no file watcher with id {args.id!r}")
        save_watcher_config(
            db_path.parent,
            WatcherConfig(
                shadps4_dirs=cfg.shadps4_dirs,
                rpcs3_dirs=cfg.rpcs3_dirs,
                appid_dirs=cfg.appid_dirs,
                file_watchers=remaining,
            ),
        )
        print(f"removed file watcher {args.id!r}")
        return 0

    # add
    conn = open_database(db_path)
    try:
        game = find_game(conn, args.game)
        if game is None:
            raise RegistryError(f"no game named {args.game!r}")
        spec = FileWatchSpec(
            id=args.id.strip(),
            game=game.name,
            file_path=args.path.resolve(),
            format=args.format,
        )
        updated = tuple(fw for fw in cfg.file_watchers if fw.id != spec.id) + (spec,)
        save_watcher_config(
            db_path.parent,
            WatcherConfig(
                shadps4_dirs=cfg.shadps4_dirs,
                rpcs3_dirs=cfg.rpcs3_dirs,
                appid_dirs=cfg.appid_dirs,
                file_watchers=updated,
            ),
        )
        print(f"saved file watcher {spec.id!r} ({spec.format}) for {game.name!r} -> {spec.file_path}")
        if args.sync:
            synced = sync_file_watch_spec(conn, spec)
            if synced is None:
                print("  sync: file missing, unreadable, or contained no entries")
            else:
                _gid, _gname, summary = synced
                print(
                    f"  sync: {summary.definitions_seen} seen, "
                    f"{summary.newly_unlocked} newly unlocked, "
                    f"{summary.already_unlocked} already unlocked"
                )
    finally:
        conn.close()
    return 0


def _cmd_score(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        sources = args.source or None
        sc = load_profile_score(conn, sources=sources)
    finally:
        conn.close()
    pct = sc.level_progress * 100.0
    print(f"Player Rank  : Level {sc.level} · {sc.rank}  ({sc.points_into_level}/{sc.points_for_next_level} XP, {pct:.1f}% to Level {sc.level + 1})")
    print(f"Total XP     : {sc.total_xp:,} XP across {sc.total_unlocks:,} unlock(s)  (unlocks: {sc.xp_from_unlocks:,} XP, mastery bonus: {sc.mastery_bonus_xp:,} XP across {sc.completed_games} completed game(s))")
    g = sc.counts_by_grade
    print(
        f"Grades       : Platinum {g['platinum']} | Gold {g['gold']} | Silver {g['silver']} | "
        f"Bronze {g['bronze']} | Ungraded {g['ungraded']}"
    )
    if sc.points_by_source:
        print("By provenance:")
        for src, pts in sorted(sc.points_by_source.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  {src:<18} {pts:,} XP")
    return 0


def _cmd_import_gog_local(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        res = sync_gog_local_achievements(
            conn, gog_db_path=args.gog_db, name_filter=args.filter
        )
    finally:
        conn.close()
    if res.games_synced == 0:
        print("no GOG Galaxy local achievements found")
        return 0
    print(
        f"GOG local import: {res.games_synced} game(s) ({res.games_created} new), "
        f"{res.definitions_seen} definitions, {res.newly_unlocked} newly unlocked, "
        f"{res.already_unlocked} already unlocked"
    )
    return 0


def _cmd_startup(args, db_path: Path, _factory) -> int:
    action = args.startup_action
    if action == "status":
        val = get_windows_startup()
        if val:
            print(f"Windows startup: ENABLED\n  command: {val}")
        else:
            print("Windows startup: DISABLED")
        return 0
    if action == "enable":
        cmd = build_startup_command(port=args.port, db_path=db_path if args.db else None)
        saved = set_windows_startup(True, command=cmd)
        print(f"Windows startup enabled:\n  {saved}")
        return 0
    set_windows_startup(False)
    print("Windows startup disabled")
    return 0


def _cmd_tray(args, db_path: Path, factory: ProviderFactory) -> int:
    from .browser_auth import open_dashboard_window
    from .server import make_server
    from .settings import load_user_settings
    from .tray import build_restart_tray_args, compute_package_fingerprint

    rules = _load_rules_arg(args.rules) if args.rules is not None else None
    open_database(db_path).close()

    # Retry briefly when restarting in-place so the outgoing tray releases the port cleanly
    server = None
    deadline = time.monotonic() + (8.0 if getattr(args, "wait_port", False) else 0.0)
    while True:
        try:
            server = make_server(db_path, port=args.port)
            break
        except OSError as exc:
            if getattr(exc, "winerror", None) == 10048 or exc.errno in (48, 98, 10048):
                if time.monotonic() < deadline:
                    time.sleep(0.15)
                    continue
                print(
                    f"Achievement Tracker is already running on http://127.0.0.1:{args.port}/ "
                    "(check your Windows System Tray or another terminal window and quit it first, "
                    "or pass --port <number>).",
                    file=sys.stderr,
                )
                return 1
            raise

    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    stop = threading.Event()
    provider = factory()
    tray_ctrl: dict[str, Callable[[], None]] = {}

    server_thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="dashboard", daemon=True
    )
    server_thread.start()

    monitor_holder: list[threading.Thread] = []

    def _start_monitor_thread() -> threading.Thread:
        t = threading.Thread(
            target=run_monitor,
            args=(db_path, provider),
            kwargs={
                "interval": args.interval,
                "grace": args.grace,
                "stop": stop,
                "rules": rules,
                "enable_notifications": not args.no_notify,
            },
            name="monitor",
            daemon=True,
        )
        t.start()
        monitor_holder[:] = [t]
        return t

    monitor_thread = _start_monitor_thread()

    connector_srv = None
    connector_thread = None
    handshake_path: Path | None = None
    if args.with_connector:
        from .connector import make_connector_server

        connector_srv = make_connector_server(db_path, port=args.connector_port)
        connector_thread = threading.Thread(
            target=connector_srv.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="connector",
            daemon=True,
        )
        connector_thread.start()
        server.connector_port = connector_srv.server_address[1]
        handshake_path = connector_srv.write_handshake_file(
            db_path.parent / "runtime-connector.json"
        )

    if not args.no_browser:
        want_app = (not getattr(args, "browser_tab", False)) and (
            load_user_settings(db_path.parent).launch_mode == "app"
        )
        open_dashboard_window(url, app_window=want_app)

    def _request_restart() -> None:
        fn = tray_ctrl.get("request_restart")
        if fn is not None:
            fn()

    server.on_restart_requested = _request_restart

    # Self-healing watchdog + automatic background self-reload whenever package code updates on disk
    initial_code_fp = compute_package_fingerprint(include_ui=False)
    if "PYTEST_CURRENT_TEST" not in os.environ:
        def _auto_reload_loop() -> None:
            pending_fp: str | None = None
            pending_since = 0.0
            while not stop.wait(3.0):
                # 1. Self-heal if monitor or dashboard thread ever stopped unexpectedly
                if not stop.is_set():
                    if not server_thread.is_alive():
                        _request_restart()
                        return
                    cur_mon = monitor_holder[0] if monitor_holder else None
                    if cur_mon is None or not cur_mon.is_alive():
                        try:
                            _start_monitor_thread()
                        except Exception:
                            _request_restart()
                            return
                # 2. Hot-reload cleanly whenever installed code updates on disk
                cur_fp = compute_package_fingerprint(include_ui=False)
                if cur_fp == initial_code_fp or cur_fp == "unknown":
                    pending_fp = None
                    continue
                if cur_fp != pending_fp:
                    pending_fp = cur_fp
                    pending_since = time.monotonic()
                    continue
                # Wait until multi-file updates settle for >= 1.5s before restarting
                if time.monotonic() - pending_since >= 1.5:
                    _request_restart()
                    return

        threading.Thread(target=_auto_reload_loop, name="auto-reload", daemon=True).start()

    def _on_backup() -> str:
        stamp = utc_now().strftime("%Y%m%d-%H%M%S")
        dest = db_path.parent / "backups" / f"tracker-{stamp}.db"
        backup_database(db_path, dest)
        return str(dest)

    def _on_wake() -> None:
        # Touch DB cleanly on Windows resume and ensure monitor thread is alive
        try:
            c = open_database(db_path)
            c.close()
        except Exception:
            pass
        cur_mon = monitor_holder[0] if monitor_holder else None
        if not stop.is_set() and (cur_mon is None or not cur_mon.is_alive()):
            try:
                _start_monitor_thread()
            except Exception:
                pass

    def _on_quit() -> None:
        stop.set()
        server.shutdown()
        server.server_close()
        if connector_srv is not None:
            connector_srv.shutdown()
            connector_srv.server_close()
        if handshake_path is not None:
            handshake_path.unlink(missing_ok=True)
        if connector_thread is not None:
            connector_thread.join(timeout=3)
        cur_mon = monitor_holder[0] if monitor_holder else monitor_thread
        cur_mon.join(timeout=3)
        server_thread.join(timeout=3)

    def _on_restart() -> None:
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        launcher = str(pyw if pyw.is_file() else exe)
        restart_args = build_restart_tray_args(
            db_path=db_path if getattr(args, "db", None) else None,
            port=port,
            with_connector=bool(args.with_connector),
            connector_port=int(args.connector_port),
            interval=float(args.interval),
            grace=float(args.grace),
            no_notify=bool(args.no_notify),
            rules=args.rules,
        )
        flags = 0
        if sys.platform == "win32":
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
        try:
            subprocess.Popen(
                [launcher, *restart_args],
                close_fds=True,
                creationflags=flags,
            )
        except OSError:
            pass

    run_windows_tray(
        dashboard_url=url,
        icon_path=db_path.parent / "cache" / "tray.ico",
        data_dir=db_path.parent,
        on_backup=_on_backup,
        on_quit=_on_quit,
        on_restart=_on_restart,
        on_wake=_on_wake,
        controller=tray_ctrl,
        tooltip=f"Achievement Tracker (127.0.0.1:{port})",
    )
    return 0


def _cmd_match_steam_catalog(args, db_path: Path, _factory) -> int:
    import time

    api_key = resolve_secret("steam_api_key") if args.sync_schemas else None
    if args.sync_schemas and not api_key:
        raise CredentialError("STEAM_API_KEY is not configured; run 'achievement-tracker secret set steam_api_key'")

    conn = open_database(db_path)
    try:
        if args.game:
            target = find_game(conn, args.game)
            if target is None:
                raise RegistryError(f"no game named {args.game!r}")
            candidates = [target]
        else:
            game_ids_only = {
                int(r[0]) for r in conn.execute("SELECT id FROM games WHERE category = 'game'")
            }
            candidates = [g for g in list_games(conn) if g.id in game_ids_only]

        have_steam_defs = {
            int(r[0])
            for r in conn.execute(
                "SELECT DISTINCT game_id FROM achievements "
                "WHERE game_id IS NOT NULL AND source = 'platform_import' "
                "AND lower(coalesce(platform, '')) = 'steam'"
            )
        }
        to_process = [g for g in candidates if g.id not in have_steam_defs]
        if args.limit is not None:
            to_process = to_process[: max(0, args.limit)]
        if not to_process:
            print("all games already have Steam achievement catalogs")
            return 0

        from .discovery import _read_local_steam_appid

        matched = 0
        unmatched = 0
        total_defs = 0
        for idx, g in enumerate(to_process):
            existing_links = [e for e in list_external_ids(conn, game_id=g.id) if e.platform == "steam"]
            appid = existing_links[0].external_id if existing_links else None
            hit_name = g.name
            if not appid:
                for r_exec in conn.execute(
                    "SELECT install_dir, exe_path FROM game_executables WHERE game_id = ? AND excluded = 0",
                    (g.id,),
                ):
                    idir = Path(str(r_exec["install_dir"])) if r_exec["install_dir"] else None
                    epath = Path(str(r_exec["exe_path"])) if r_exec["exe_path"] else None
                    base_dir = idir or (epath.parent if epath else None)
                    if base_dir is not None:
                        local_aid = _read_local_steam_appid(base_dir, epath)
                        if local_aid:
                            appid = local_aid
                            break
            if not appid:
                if idx > 0:
                    time.sleep(0.15)
                try:
                    hit = search_steam_app_by_title(g.name, data_dir=db_path.parent)
                except AdapterError as exc:
                    print(f"  skipped {g.name!r}: {exc}", file=sys.stderr)
                    unmatched += 1
                    continue
                if hit is None:
                    unmatched += 1
                    continue
                appid = hit.app_id
                hit_name = hit.name
            matched += 1
            if args.dry_run:
                print(f"[dry-run] {g.name} -> steam:{appid} ({hit_name})")
                continue
            if not existing_links:
                try:
                    set_external_id(conn, g.id, "steam", appid)
                except RegistryError:
                    print(f"  already linked elsewhere: {g.name} (steam:{appid})")
                    continue
            line = f"linked {g.name} -> steam:{appid}"
            if args.sync_schemas and api_key:
                try:
                    items = fetch_steam_schema_only(
                        api_key=api_key, app_id=appid, data_dir=db_path.parent
                    )
                    if items:
                        s = record_imported_achievements(
                            conn,
                            game_id=g.id,
                            items=items,
                            source="platform_import",
                            origin="platform_import",
                            verification_level="platform_verified",
                            adapter_id="steam",
                        )
                        total_defs += s.definitions_seen
                        line += f" ({s.definitions_seen} achievements)"
                    else:
                        line += " (0 Steam achievements)"
                except AdapterError as exc:
                    line += f" (schema error: {exc})"
            print(line, flush=True)

        print(
            f"-- checked {len(to_process)} game(s): "
            f"{matched} matched, {unmatched} unmatched"
            + (f", {total_defs} achievement definitions imported" if args.sync_schemas and not args.dry_run else "")
        )
        if args.cache_icons and not args.dry_run and matched > 0:
            c = cache_icons_for_database(
                conn,
                cache_dir=db_path.parent / "cache" / "icons",
                platform="steam",
            )
            print(
                f"icons cached: {c.downloaded} downloaded, "
                f"{c.already_cached} already cached, {c.failed} failed"
            )
    finally:
        conn.close()
    return 0


def _cmd_sync_rarity(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        gid = None
        if args.game:
            target = find_game(conn, args.game)
            if target is None:
                raise RegistryError(f"no game named {args.game!r}")
            gid = target.id
        games_upd = 0
        rows_upd = 0
        ran_any = False
        last_disabled: PluginDisabledError | None = None
        try:
            sg, sr = sync_steam_rarity_for_database(
                conn, data_dir=db_path.parent, game_id=gid, limit=args.limit
            )
            games_upd += sg
            rows_upd += sr
            ran_any = True
        except PluginDisabledError as exc:
            last_disabled = exc
        npsso = resolve_secret("psn_npsso") or ""
        if npsso:
            try:
                pg, pr = sync_psn_rarity_for_database(
                    conn, npsso=npsso, data_dir=db_path.parent, game_id=gid, limit=args.limit
                )
                games_upd += pg
                rows_upd += pr
                ran_any = True
            except PluginDisabledError as exc:
                last_disabled = exc
        if not ran_any and last_disabled is not None:
            raise last_disabled
    finally:
        conn.close()
    print(f"synced global rarity: {games_upd} game(s), {rows_upd} achievement(s) updated")
    return 0


def _cmd_sync_metadata(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        gid = None
        if args.game:
            target = find_game(conn, args.game)
            if target is None:
                raise RegistryError(f"no game named {args.game!r}")
            gid = target.id
        games_upd = 0
        rows_upd = 0
        ran_any = False
        last_disabled: PluginDisabledError | None = None
        try:
            sg, sr = sync_steam_descriptions_and_hidden(
                conn,
                data_dir=db_path.parent,
                api_key=resolve_secret("steam_api_key"),
                game_id=gid,
            )
            games_upd += sg
            rows_upd += sr
            ran_any = True
        except PluginDisabledError as exc:
            last_disabled = exc
        npsso = resolve_secret("psn_npsso") or ""
        if npsso:
            try:
                pg, pr = sync_psn_hidden_and_descriptions(
                    conn, npsso=npsso, data_dir=db_path.parent, game_id=gid
                )
                games_upd += pg
                rows_upd += pr
                _gg, gr = sync_psn_trophy_groups_for_database(
                    conn, npsso=npsso, data_dir=db_path.parent, game_id=gid
                )
                rows_upd += gr
                ran_any = True
            except PluginDisabledError as exc:
                last_disabled = exc
        if not ran_any and last_disabled is not None:
            raise last_disabled
    finally:
        conn.close()
    print(f"synced hidden flags & descriptions: {games_upd} game(s), {rows_upd} achievement(s) updated")
    return 0


def _sync_ended_valorant_if_configured(
    conn: sqlite3.Connection, data_dir: Path, ended_game_ids: Sequence[int]
) -> int:
    """Best-effort post-session VALORANT match sync (only if enabled, key set, and Riot ID saved)."""
    if not ended_game_ids:
        return 0
    if "valorant" not in load_enabled_plugins(data_dir):
        return 0
    api_key = resolve_secret("valorant_api_key")
    if not api_key:
        return 0
    vstate = load_valorant_state(data_dir)
    if not vstate.get("name") or not vstate.get("tag"):
        return 0
    names = {g.id: g.name for g in list_games(conn)}
    if not any("valorant" in names.get(gid, "").casefold() for gid in ended_game_ids):
        return 0
    try:
        res = sync_valorant_matches(conn, api_key=api_key, data_dir=data_dir)
        if res.newly_unlocked > 0:
            print(
                f"synced VALORANT matches ({res.riot_id}): "
                f"{res.new_matches_processed} new match(es), {res.newly_unlocked} trophy unlocked",
                flush=True,
            )
        return res.newly_unlocked
    except (AdapterError, PluginDisabledError):
        return 0


def _cmd_import_valorant(args, db_path: Path, _factory) -> int:
    api_key = resolve_secret("valorant_api_key") or ""
    conn = open_database(db_path)
    try:
        res = sync_valorant_matches(
            conn,
            api_key=api_key,
            data_dir=db_path.parent,
            name=args.name,
            tag=args.tag,
            region=args.region,
            size=args.size,
        )
    finally:
        conn.close()
    st = res.stats
    print(
        f"VALORANT sync ({res.riot_id}, {res.region.upper()}): "
        f"{res.new_matches_processed} new match(es) processed ({res.matches_fetched} fetched), "
        f"{res.newly_unlocked} newly unlocked, {res.already_unlocked} already unlocked"
    )
    print(
        f"  tracked totals ({st['matches']} matches): "
        f"{st['kills']} kills | {st['wins']} wins | {st['headshots']} HS | "
        f"{st['damage']:,} dmg | {st['ability_casts']} abilities | {st['ultimate_casts']} ults"
    )
    if res.unlocked_titles:
        print("  unlocked: " + ", ".join(res.unlocked_titles))
    return 0


def _cmd_sync_playtime(_args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        st = sync_steam_playtime(
            conn,
            api_key=resolve_secret("steam_api_key"),
            data_dir=db_path.parent,
        )
        print(f"Steam playtime synced: {st.games_updated} game(s) ({st.total_hours_synced:.1f}h total)")
        npsso = resolve_secret("psn_npsso") or ""
        if npsso:
            try:
                ps = sync_psn_playtime(conn, npsso=npsso, data_dir=db_path.parent)
                print(f"PSN playtime synced:   {ps.games_updated} game(s) ({ps.total_hours_synced:.1f}h total)")
            except (AdapterError, PluginDisabledError) as exc:
                print(f"PSN playtime skipped:  {exc}")
    finally:
        conn.close()
    return 0


def _cmd_sync_guides(args, db_path: Path, _factory) -> int:
    conn = open_database(db_path)
    try:
        if args.game:
            game = find_game(conn, args.game)
            if game is None:
                raise RegistryError(f"no game named {args.game!r}")
            target_ids = [game.id]
        else:
            lim = max(1, int(args.limit or 15))
            rows = conn.execute(
                """
                SELECT g.id
                FROM games g
                JOIN achievements a ON a.game_id = g.id
                WHERE g.category = 'game'
                GROUP BY g.id
                HAVING SUM(CASE WHEN a.how_to_earn IS NULL OR trim(a.how_to_earn) = '' THEN 1 ELSE 0 END) > 0
                ORDER BY COUNT(a.id) DESC, g.name ASC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
            target_ids = [int(r["id"]) for r in rows]

        total_matched = 0
        total_miss = 0
        games_enriched = 0
        for gid in target_ids:
            try:
                gs = sync_how_to_earn_for_game(
                    conn,
                    gid,
                    prefer_steam_community=bool(args.steam_only),
                )
            except GuideRateLimitError as exc:
                print(f"  [rate-limited] {exc}", flush=True)
                if args.game:
                    return 2
                break
            if gs.matched > 0 or gs.missable_marked > 0:
                games_enriched += 1
                total_matched += gs.matched
                total_miss += gs.missable_marked
                miss_txt = f", {gs.missable_marked} missable" if gs.missable_marked else ""
                print(
                    f"  {gs.game_name}: {gs.matched} achievement(s){miss_txt} — {gs.source_label}",
                    flush=True,
                )
            elif args.game:
                print(f"  {gs.game_name}: no matching PowerPyx or Steam Community guide found")
        print(
            f"guides synced: {games_enriched}/{len(target_ids)} game(s) enriched, "
            f"{total_matched} achievement(s) updated, {total_miss} missable flagged"
        )
    finally:
        conn.close()
    return 0


def _cmd_sync_hoyolab_zzz(args, db_path: Path, _factory) -> int:
    ltuid = resolve_secret("hoyolab_ltuid") or ""
    ltoken = resolve_secret("hoyolab_ltoken") or ""
    res = sync_hoyolab_zzz_summary(
        data_dir=db_path.parent,
        ltuid=ltuid,
        ltoken=ltoken,
        uid=args.uid,
        server=args.server,
    )
    print(
        f"HoYoLAB ZZZ ({res.nickname} · UID {res.uid} · {res.server}): "
        f"Inter-Knot Lv.{res.inter_knot_level} | {res.achievement_count} in-game achievements | "
        f"{res.agents_count} Agents | {res.bangboos_count} Bangboos | {res.active_days} active days"
    )
    return 0


def _cmd_sync_hoyolab(_args, db_path: Path, _factory) -> int:
    ltuid = resolve_secret("hoyolab_ltuid") or ""
    ltoken = resolve_secret("hoyolab_ltoken") or ""
    res = sync_hoyolab_all_summaries(
        data_dir=db_path.parent,
        ltuid=ltuid,
        ltoken=ltoken,
    )
    summaries = res.get("summaries") or {}
    for key, info in summaries.items():
        if key == "zzz":
            print(
                f"ZZZ ({info.get('nickname')}): Inter-Knot Lv.{info.get('inter_knot_level')} | "
                f"{info.get('achievement_count')} achievements | {info.get('agents_count')} Agents"
            )
        elif key == "genshin":
            print(
                f"Genshin Impact ({info.get('nickname')}): AR {info.get('adventure_rank')} | "
                f"{info.get('achievement_count')} achievements | {info.get('characters_count')} Characters | "
                f"Spiral Abyss {info.get('spiral_abyss') or '-'}"
            )
        elif key == "hsr":
            print(
                f"Honkai: Star Rail ({info.get('nickname')}): TB Lv.{info.get('trailblaze_level')} | "
                f"{info.get('achievement_count')} achievements | {info.get('characters_count')} Characters"
            )
    return 0


def _cmd_import_xbox(args, db_path: Path, _factory) -> int:
    api_key = resolve_secret("xbox_api_key") or ""
    conn = open_database(db_path)
    try:
        res = sync_xbox_account(
            conn,
            api_key=api_key,
            data_dir=db_path.parent,
            limit=args.limit,
        )
        print(
            f"Xbox ({res.gamertag or 'account'}): synced {res.titles_synced}/{res.titles_seen} title(s), "
            f"{res.games_created} new game(s), +{res.newly_unlocked} newly unlocked "
            f"({res.already_unlocked} already unlocked)"
        )
        if args.cache_icons:
            ic = cache_icons_for_database(conn, cache_dir=db_path.parent / "cache" / "icons")
            print(f"cached {ic.downloaded} icon(s) ({ic.already_cached} already cached)")
    finally:
        conn.close()
    return 0


def _cmd_import_portable_data(args, db_path: Path, _factory) -> int:
    src = args.source_folder
    if not src:
        from .watchers import browse_folder_dialog

        picked = browse_folder_dialog("Select your PREVIOUS Achievement Tracker folder")
        if not picked:
            print("Cancelled — no folder selected.")
            return 0
        src = str(picked)
    res = import_portable_data(src, db_path.parent)
    print(f"Successfully imported your profile from: {res.source_data_dir}")
    print(f"  Database upgraded : schema v{res.schema_version}")
    print(f"  Config files      : {res.configs_copied} copied")
    print(f"  Cached icons      : {res.icons_copied} copied")
    print("You can now launch Achievement Tracker as normal!")
    return 0


_COMMANDS = {
    "add-game": _cmd_add_game,
    "link-game": _cmd_link_game,
    "add-rule": _cmd_add_rule,
    "rename-game": _cmd_rename_game,
    "find-duplicates": _cmd_find_duplicates,
    "auto-merge-duplicates": _cmd_auto_merge_duplicates,
    "merge-games": _cmd_merge_games,
    "list-games": _cmd_list_games,
    "scan": _cmd_scan,
    "processes": _cmd_processes,
    "monitor": _cmd_monitor,
    "sessions": _cmd_sessions,
    "evaluate": _cmd_evaluate,
    "achievements": _cmd_achievements,
    "status": _cmd_status,
    "score": _cmd_score,
    "backup": _cmd_backup,
    "restore": _cmd_restore,
    "export": _cmd_export,
    "relocate-drive": _cmd_relocate_drive,
    "plugin": _cmd_plugin,
    "secret": _cmd_secret,
    "import-steam": _cmd_import_steam,
    "import-steam-local": _cmd_import_steam_local,
    "sync-steam-schemas": _cmd_sync_steam_schemas,
    "match-steam-catalog": _cmd_match_steam_catalog,
    "sync-rarity": _cmd_sync_rarity,
    "sync-metadata": _cmd_sync_metadata,
    "sync-playtime": _cmd_sync_playtime,
    "import-ra": _cmd_import_ra,
    "import-psn": _cmd_import_psn,
    "import-shadps4": _cmd_import_shadps4,
    "import-rpcs3": _cmd_import_rpcs3,
    "import-gog-local": _cmd_import_gog_local,
    "import-valorant": _cmd_import_valorant,
    "sync-hoyolab-zzz": _cmd_sync_hoyolab_zzz,
    "sync-hoyolab": _cmd_sync_hoyolab,
    "import-xbox": _cmd_import_xbox,
    "watch-file": _cmd_watch_file,
    "hints": _cmd_hints,
    "sync-icons": _cmd_sync_icons,
    "sync-game-icons": _cmd_sync_game_icons,
    "sync-guides": _cmd_sync_guides,
    "build-portable": _cmd_build_portable,
    "build-installer": _cmd_build_installer,
    "import-portable-data": _cmd_import_portable_data,
    "connector": _cmd_connector,
    "test-notify": _cmd_test_notify,
    "tray": _cmd_tray,
    "startup": _cmd_startup,
    "serve": _cmd_serve,
}


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
