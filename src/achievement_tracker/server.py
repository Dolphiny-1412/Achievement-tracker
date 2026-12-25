"""Local dashboard server with achievement views and CSRF-protected actions.

Security posture (the dashboard runs on a machine that also runs browsers):

* Binds to 127.0.0.1 only; any other bind address is refused.
* Host-header allowlist: rejects DNS-rebinding attempts (anything other than
  ``127.0.0.1:<port>`` / ``localhost:<port>`` gets 403).
* Strict Content-Security-Policy: same-origin scripts and styles only, no
  inline code, no external fonts or network calls, no framing, ``form-action 'none'``.
* Read endpoints (``/``, ``/api/summary``, ``/api/sessions``, ``/api/achievements``,
  ``/api/csrf``) are strictly GET-only (405 on any other method) and open
  ``PRAGMA query_only = ON`` SQLite connections.
* State-changing endpoints live under ``POST /api/actions/*`` only, and require:
  1. Valid ``Host`` header
  2. Same-origin ``Origin`` / ``Sec-Fetch-Site`` when sent by the browser
  3. ``Content-Type: application/json`` (blocks HTML form POSTs)
  4. Constant-time match on ``X-CSRF-Token`` against the per-session random token
  5. Bounded JSON payload (<= 16 KiB)
"""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .adapters import AdapterError, PrivacyBlockedError
from .adapters.hoyolab import (
    load_hoyolab_all_state,
    load_hoyolab_zzz_state,
    sync_hoyolab_all_summaries,
    sync_hoyolab_zzz_summary,
)
from .adapters.xbox import fetch_xbox_account, sync_xbox_account
from .adapters.psn import (
    auto_match_psn_catalogs,
    auto_sync_psn_catalog_for_game,
    fetch_psn_my_online_id,
    load_psn_lookup_handles,
    refresh_psn_game_icon_urls,
    save_psn_lookup_handles,
    sync_psn_account,
    sync_psn_catalog_for_game,
    sync_psn_hidden_and_descriptions,
    sync_psn_rarity_for_database,
    sync_psn_recent_delta,
    sync_psn_trophy_groups_for_database,
)
from .adapters.retroachievements import sync_retroachievements_account
from .adapters.steam import (
    auto_enrich_game_catalogs,
    ensure_owned_steam_games_registered,
    fetch_owned_steam_appids,
    fetch_owned_steam_games,
    fetch_steam_achievements,
    fetch_steam_schema_only,
    search_steam_app_by_title,
    sync_steam_descriptions_and_hidden,
    sync_steam_rarity_for_database,
)
from .adapters.valorant import load_valorant_state, sync_valorant_matches
from .backup import BackupError, backup_database, restore_database
from .browser_auth import BrowserAuthError, interactive_browser_sign_in
from .collections import (
    CollectionError,
    create_collection,
    delete_collection,
    list_collections,
    set_game_collections,
)
from .friends import (
    FriendSnapshotError,
    compare_with_friend,
    delete_friend_profile,
    export_profile_snapshot,
    import_friend_snapshot,
    list_friend_profiles,
)
from .portable import PortableBuildError, import_portable_data
from .credentials import (
    KNOWN_SECRETS,
    CredentialError,
    CredentialStore,
    default_credential_store,
    resolve_secret,
)
from .db import open_database, transaction
from .dedup import (
    deduplicate_catalog_rows,
    load_deduplicated_achievements,
    normalize_achievement_title,
    sort_platforms,
)
from .discovery import (
    DEFAULT_FOLDER_EXCLUDED_PROCESSES,
    _read_local_steam_appid,
    find_local_steam_id,
    find_steam_root,
    reclassify_known_apps,
    register_discovered,
    scan_battlenet,
    scan_common_game_folders,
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
from .game_icons import (
    cached_icon_aspect,
    clear_game_hero,
    save_custom_game_hero,
    save_custom_game_icon,
    sync_game_icons,
    use_sidebar_icon_as_cover,
)
from .gog_local import GogLocalError, sync_gog_local_achievements
from .guides import GuideRateLimitError, set_achievement_how_to_earn, sync_how_to_earn_for_game
from .hints import (
    HintError,
    UnknownAchievementError,
    available_hint_tiers_by_achievement,
    export_hint_pack,
    get_achievement_hints,
    import_hint_pack,
    set_achievement_hint,
    set_achievement_spoiler_meta,
)
from .icons import MIME_BY_EXT, cache_icons_for_database, is_safe_cached_relpath
from .paths import is_portable
from .presence import load_live_presence
from .playtime import (
    combine_game_playtime,
    load_all_platform_playtime_with_synced,
    local_seconds_after,
    set_game_platform_playtime,
    sync_psn_playtime,
    sync_save_playtime,
    sync_steam_playtime,
)
from .settings import load_user_settings, save_user_settings
from .screen_watcher import (
    add_custom_visual_rule,
    list_all_visual_rules,
    remove_custom_visual_rule,
    test_windows_ocr_now,
)
from .tray import TrayError, compute_package_fingerprint, get_windows_startup, set_windows_startup
from .plugins import (
    BUILTIN_MANIFESTS,
    PluginDisabledError,
    load_enabled_plugins,
    set_plugin_enabled,
)
from .processes import ProcessProvider, ProviderError, default_process_provider
from .registry import (
    RegistryError,
    add_alias,
    add_executable,
    add_game,
    auto_merge_duplicate_games,
    find_auto_merge_groups,
    find_game_by_external_id,
    find_game_loose,
    list_external_ids,
    list_games,
    merge_games,
    rename_game,
    set_external_id,
    set_game_auto_match,
    set_game_category,
    set_game_devices,
    set_game_hidden,
    set_game_rating_and_notes,
    sort_devices,
    unlink_game_platform_match,
)
from .rules import compute_rule_progress, load_default_rules
from .runs import (
    RunError,
    delete_game_run,
    end_game_run,
    list_game_runs,
    start_game_run,
    toggle_run_unlock,
)
from .rpcs3 import RPCS3Error, discover_rpcs3_trophy_dirs, sync_rpcs3_trophy_dir
from .scoring import effective_grade, is_xp_eligible, load_profile_score, xp_for_achievement
from .shadps4 import (
    ShadPS4Error,
    default_shadps4_roots,
    discover_shadps4_trophy_xmls,
    sync_shadps4_trophy_xml,
)
from .steam_local import LocalSteamError, read_local_steam_achievements
from .timeutil import Clock, from_iso, to_iso, utc_now
from .unlocks import (
    UnknownGameError,
    evaluate_database,
    list_unlocks,
    load_session_facts,
    manual_toggle_achievement_unlock,
    record_imported_achievements,
    record_manual_achievement,
    sync_derived_platinums,
)
from .watchers import (
    BULK_MAP_FORMATS,
    FileWatchSpec,
    WatcherConfig,
    WatcherConfigError,
    auto_discover_appid_directories,
    browse_achievement_file_dialog,
    browse_folder_dialog,
    discover_appid_achievement_files,
    find_achievement_files_for_game,
    link_local_steam_appids,
    load_watcher_config,
    save_watcher_config,
    scan_device_achievement_files,
    sync_appid_directory,
    sync_file_watch_spec,
    sync_install_dir_achievements,
)

UI_DIR = Path(__file__).parent / "ui"
ALLOWED_BIND_HOSTS = {"127.0.0.1", "localhost"}
STALE_AFTER_SECONDS = 30
MAX_ACTION_BODY_BYTES = 16 * 1024

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}
STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
ACTION_ROUTES = frozenset(
    {
        "/api/actions/add-game",
        "/api/actions/rename-game",
        "/api/actions/manual-achievement",
        "/api/actions/evaluate",
        "/api/actions/backup",
        "/api/actions/scan-library",
        "/api/actions/import-steam-local",
        "/api/actions/sync-all",
        "/api/actions/sync-game",
        "/api/actions/import-steam",
        "/api/actions/import-psn",
        "/api/actions/save-account-secret",
        "/api/actions/delete-account-secret",
        "/api/actions/browser-signin",
        "/api/actions/match-steam-catalog",
        "/api/actions/match-psn-catalog",
        "/api/actions/fetch-psn-catalog",
        "/api/actions/set-psn-lookup-handles",
        "/api/actions/sync-rarity",
        "/api/actions/sync-metadata",
        "/api/actions/import-gog-local",
        "/api/actions/sync-valorant",
        "/api/actions/sync-hoyolab-zzz",
        "/api/actions/sync-hoyolab",
        "/api/actions/import-xbox",
        "/api/actions/set-game-review",
        "/api/actions/sync-playtime",
        "/api/actions/set-platform-playtime",
        "/api/actions/save-settings",
        "/api/actions/import-shadps4",
        "/api/actions/import-rpcs3",
        "/api/actions/sync-icons",
        "/api/actions/sync-game-icons",
        "/api/actions/set-game-icon",
        "/api/actions/set-startup",
        "/api/actions/restart-app",
        "/api/actions/test-screen-ocr",
        "/api/actions/add-visual-rule",
        "/api/actions/remove-visual-rule",
        "/api/actions/toggle-plugin",
        "/api/actions/merge-games",
        "/api/actions/auto-merge-duplicates",
        "/api/actions/undo-last-merge",
        "/api/actions/set-hint",
        "/api/actions/import-hints",
        "/api/actions/fetch-game-guides",
        "/api/actions/set-how-to-earn",
        "/api/actions/add-watch-file",
        "/api/actions/remove-watch-file",
        "/api/actions/sync-watch-file",
        "/api/actions/toggle-achievement",
        "/api/actions/set-game-status",
        "/api/actions/toggle-pin",
        "/api/actions/toggle-hunting",
        "/api/actions/add-appid-dir",
        "/api/actions/remove-appid-dir",
        "/api/actions/auto-find-appid-dirs",
        "/api/actions/scan-device-achievement-files",
        "/api/actions/find-game-achievement-file",
        "/api/actions/browse-achievement-file",
        "/api/actions/browse-folder",
        "/api/actions/add-game-folder",
        "/api/actions/remove-game-folder",
        "/api/actions/set-watcher-options",
        "/api/actions/set-game-category",
        "/api/actions/set-game-hidden",
        "/api/actions/unlink-platform-match",
        "/api/actions/classify-apps",
        "/api/actions/set-game-devices",
        "/api/actions/start-run",
        "/api/actions/end-run",
        "/api/actions/delete-run",
        "/api/actions/toggle-run-unlock",
        "/api/actions/create-collection",
        "/api/actions/delete-collection",
        "/api/actions/set-game-collections",
        "/api/actions/import-friend",
        "/api/actions/delete-friend",
        "/api/actions/import-old-data",
        "/api/actions/preview-sound",
        "/api/actions/set-custom-sound",
        "/api/actions/import-ra",
    }
)
VALID_GAME_STATUSES = frozenset({"playing", "completed", "backlog", "on_hold", "dropped"})
MAX_PINNED_SHOWCASE = 6
MAX_HINT_IMPORT_BODY_BYTES = 256 * 1024
MAX_ICON_UPLOAD_BODY_BYTES = 3 * 1024 * 1024
_PLUGIN_SECRETS = {
    "steam": "steam_api_key",
    "psn": "psn_npsso",
    "retroachievements": "ra_api_key",
    "valorant": "valorant_api_key",
    "hoyolab": "hoyolab_ltoken",
    "xbox": "xbox_api_key",
}
_PLUGIN_ALL_SECRETS: dict[str, tuple[str, ...]] = {
    "steam": ("steam_api_key",),
    "psn": ("psn_npsso",),
    "retroachievements": ("ra_api_key",),
    "valorant": ("valorant_api_key",),
    "hoyolab": ("hoyolab_ltuid", "hoyolab_ltoken"),
    "xbox": ("xbox_api_key",),
}
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_ACCOUNT_PROFILES_FILE = "account_profiles.json"
_VDF_LOGINUSER_RE = re.compile(r'"(\d{17})"\s*\{([^}]*)\}', re.S)
_VDF_PERSONA_RE = re.compile(r'"PersonaName"\s*"([^"]+)"', re.I)
_VDF_MOSTRECENT_RE = re.compile(r'"MostRecent"\s*"1"', re.I)


def _load_account_profiles(data_dir: Path) -> dict[str, str]:
    path = data_dir / _ACCOUNT_PROFILES_FILE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k).strip().lower(): str(v).strip()[:80]
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
    }


def _save_account_profile(data_dir: Path, provider: str, label: str | None) -> None:
    key = provider.strip().lower()
    profiles = _load_account_profiles(data_dir)
    if label and label.strip():
        profiles[key] = label.strip()[:80]
    else:
        profiles.pop(key, None)
    path = data_dir / _ACCOUNT_PROFILES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profiles, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _read_local_steam_persona() -> str | None:
    root = find_steam_root()
    if root is None:
        return None
    vdf = root / "config" / "loginusers.vdf"
    try:
        if not vdf.is_file() or vdf.stat().st_size > 1024 * 1024:
            return None
        text = vdf.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    fallback: str | None = None
    for _sid, block in _VDF_LOGINUSER_RE.findall(text):
        pm = _VDF_PERSONA_RE.search(block)
        if not pm:
            continue
        name = pm.group(1).strip()
        if not name:
            continue
        if _VDF_MOSTRECENT_RE.search(block):
            return name
        if fallback is None:
            fallback = name
    return fallback


def _resolve_account_label(
    provider: str,
    data_dir: Path,
    store: CredentialStore | None,
    *,
    captured_label: str | None = None,
    allow_network: bool = True,
) -> str | None:
    pid = provider.strip().lower()
    if captured_label and captured_label.strip():
        return captured_label.strip()[:80]
    in_pytest = "PYTEST_CURRENT_TEST" in os.environ
    if pid == "psn":
        if allow_network and not in_pytest:
            npsso = resolve_secret("psn_npsso", store=store) or ""
            if npsso:
                oid = fetch_psn_my_online_id(npsso)
                if oid:
                    return oid
    elif pid == "steam":
        if not in_pytest:
            return _read_local_steam_persona()
    elif pid == "hoyolab":
        hstate = load_hoyolab_zzz_state(data_dir)
        nick = str(hstate.get("nickname") or "").strip()
        if nick:
            return nick
        if allow_network and not in_pytest:
            ltuid = resolve_secret("hoyolab_ltuid", store=store) or ""
            ltoken = resolve_secret("hoyolab_ltoken", store=store) or ""
            if ltuid and ltoken:
                try:
                    hres = sync_hoyolab_zzz_summary(data_dir=data_dir, ltuid=ltuid, ltoken=ltoken)
                    if hres.nickname:
                        return hres.nickname
                except (AdapterError, PluginDisabledError, OSError):
                    pass
    elif pid == "valorant":
        vstate = load_valorant_state(data_dir)
        vname = str(vstate.get("name") or "").strip()
        vtag = str(vstate.get("tag") or "").strip()
        if vname and vtag:
            vreg = str(vstate.get("region") or "").strip().upper()
            return f"{vname}#{vtag}" + (f" ({vreg})" if vreg else "")
    elif pid == "xbox":
        if allow_network and not in_pytest:
            xkey = resolve_secret("xbox_api_key", store=store) or ""
            if xkey:
                try:
                    _xuid, gt = fetch_xbox_account(api_key=xkey, data_dir=data_dir)
                    if gt:
                        return gt
                except (AdapterError, PluginDisabledError, OSError):
                    pass
    return None


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        port: int,
        db_path: Path,
        clock: Clock = utc_now,
        provider_factory: Callable[[], ProcessProvider] | None = None,
        credential_store: CredentialStore | None = None,
    ) -> None:
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.db_path = Path(db_path)
        self.clock = clock
        self.csrf_token = secrets.token_hex(32)
        self.provider_factory = provider_factory or default_process_provider
        self.credential_store = credential_store
        self.connector_port: int | None = None
        self.code_fingerprint: str = compute_package_fingerprint(include_ui=False)
        self.on_restart_requested: Callable[[], None] | None = None

    def current_build_id(self) -> str:
        return f"{self.code_fingerprint}:{compute_package_fingerprint(include_ui=True)}"

    @property
    def allowed_hosts(self) -> set[str]:
        port = self.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def shutdown_request(self, request: socket.socket) -> None:  # type: ignore[override]
        """Graceful RFC 7230 §6.6 TCP tear-down to prevent Winsock2 loopback RST/stalls on large bodies."""
        try:
            request.shutdown(socket.SHUT_WR)
            request.settimeout(0.25)
            drained = 0
            while drained < 65536:
                chunk = request.recv(4096)
                if not chunk:
                    break
                drained += len(chunk)
        except OSError:
            pass
        self.close_request(request)


def make_server(
    db_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    clock: Clock = utc_now,
    provider_factory: Callable[[], ProcessProvider] | None = None,
    credential_store: CredentialStore | None = None,
) -> DashboardServer:
    if host not in ALLOWED_BIND_HOSTS:
        raise ValueError(f"refusing to bind to {host!r}: the dashboard is loopback-only")
    return DashboardServer(
        port,
        Path(db_path),
        clock,
        provider_factory=provider_factory,
        credential_store=credential_store,
    )


def _read_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _duration(start: str, stop: str | None) -> float:
    if not stop:
        return 0.0
    return max(0.0, (from_iso(stop) - from_iso(start)).total_seconds())


def _icons_cache_for_conn(conn: sqlite3.Connection) -> Path | None:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        if row and row[2]:
            return Path(str(row[2])).parent / "cache" / "icons"
    except sqlite3.Error:
        pass
    return None


def build_summary(
    conn: sqlite3.Connection,
    clock: Clock = utc_now,
    *,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    now = clock()
    stale_cutoff = to_iso(now - timedelta(seconds=STALE_AFTER_SECONDS))
    icons_dir = cache_dir if cache_dir is not None else _icons_cache_for_conn(conn)
    data_dir_resolved = icons_dir.parent.parent if icons_dir is not None else None
    user_settings = load_user_settings(data_dir_resolved) if data_dir_resolved is not None else None
    combine_pt = bool(user_settings.combine_platform_playtime) if user_settings is not None else True
    profile_name = (user_settings.profile_name.strip() if user_settings is not None else "") or ""
    platform_playtime_with_synced = load_all_platform_playtime_with_synced(conn)

    # Separate real visible games from non-game apps ('app') and user-hidden entries ('hidden=1')
    # so hidden games/apps never appear in counts, playtime, shelves, recap, or XP.
    app_ids = {int(r[0]) for r in conn.execute("SELECT id FROM games WHERE category = 'app'")}
    hidden_ids = {int(r[0]) for r in conn.execute("SELECT id FROM games WHERE hidden = 1")}
    excluded_ids = app_ids | hidden_ids

    # Deduplicate cross-platform official achievements (e.g., PSN + Steam on the same game)
    # so counts, trophy grades, and profile score never double-count the same achievement.
    all_deduped = load_deduplicated_achievements(conn)
    deduped = [item for item in all_deduped if item.get("game_id") not in excluded_ids]
    unlock_counts: dict[int | None, int] = {}
    def_counts: dict[int | None, int] = {}
    total_unlocks = 0
    total_definitions = 0
    trophy_grades: dict[str, int] = {"platinum": 0, "gold": 0, "silver": 0, "bronze": 0}
    grades_by_game: dict[int, dict[str, int]] = {}

    for item in all_deduped:
        gid = int(item["game_id"]) if item.get("game_id") is not None else None
        is_excluded = gid in excluded_ids
        def_counts[gid] = def_counts.get(gid, 0) + 1
        if not is_excluded:
            total_definitions += 1
        if item["unlocked"]:
            unlock_counts[gid] = unlock_counts.get(gid, 0) + 1
            if not is_excluded:
                total_unlocks += 1
            g_key = str(item["grade"]).lower() if item.get("grade") else ""
            if g_key in trophy_grades:
                if not is_excluded:
                    trophy_grades[g_key] += 1
                if gid is not None:
                    bucket = grades_by_game.setdefault(
                        gid, {"platinum": 0, "gold": 0, "silver": 0, "bronze": 0}
                    )
                    bucket[g_key] += 1

    def _serialize_shelf_item(r: Mapping[str, Any]) -> dict[str, Any]:
        gid = int(r["game_id"]) if r.get("game_id") is not None else None
        is_un = bool(r["unlocked"])
        icon = (
            _local_icon_route(r.get("icon_path"))
            if is_un
            else (_local_icon_route(r.get("icon_locked_path")) or _local_icon_route(r.get("icon_path")))
        )
        return {
            "achievement_id": int(r["achievement_id"]),
            "game_id": gid,
            "game_name": game_names_map.get(gid) if gid is not None else None,
            "key": r.get("key"),
            "title": r["title"],
            "description": r.get("description"),
            "how_to_earn": r.get("how_to_earn"),
            "how_to_earn_source": r.get("how_to_earn_source"),
            "source": r["source"],
            "platform": r["platform"],
            "platforms": r.get("platforms", []),
            "unlocked_platforms": r.get("unlocked_platforms", []),
            "grade": r["grade"],
            "grade_inferred": bool(r.get("grade_inferred")),
            "rarity_percent": r.get("rarity_percent"),
            "xp": (
                xp_for_achievement(None if r.get("grade_inferred") else r["grade"], r.get("rarity_percent"))
                if (not is_un or is_xp_eligible(str(r["source"]), r.get("verification_level")))
                else 0
            ),
            "icon": icon,
            "unlocked": is_un,
            "unlocked_at": r.get("unlocked_at"),
            "verification_level": r.get("verification_level"),
            "origin": r.get("origin"),
            "is_hidden": bool(r.get("is_hidden")),
            "missable": bool(r.get("missable")),
            "pinned": bool(r.get("pinned")),
            "hunting": bool(r.get("hunting")),
        }

    recent_unlocks = []
    game_names_map = {int(r["id"]): str(r["name"]) for r in conn.execute("SELECT id, name FROM games")}
    unlocked_recent = [x for x in deduped if x["unlocked"] and x.get("unlocked_at")]
    unlocked_recent.sort(key=lambda x: (str(x["unlocked_at"]), int(x["achievement_id"])), reverse=True)
    for r in unlocked_recent[:8]:
        recent_unlocks.append(_serialize_shelf_item(r))

    pinned_raw = [x for x in deduped if x.get("pinned")]
    pinned_raw.sort(
        key=lambda x: (str(x.get("pinned_at") or ""), int(x["achievement_id"])),
        reverse=True,
    )
    pinned_showcase = [_serialize_shelf_item(r) for r in pinned_raw[:MAX_PINNED_SHOWCASE]]

    hunting_raw = [x for x in deduped if x.get("hunting") and not x.get("unlocked")]
    hunting_raw.sort(
        key=lambda x: (str(x.get("hunting_at") or ""), int(x["achievement_id"])),
        reverse=True,
    )
    hunting_targets = [_serialize_shelf_item(r) for r in hunting_raw[:12]]

    grade_rank_shelf = {"platinum": 0, "gold": 1, "silver": 2, "bronze": 3}
    rarest_raw = [
        x
        for x in deduped
        if x["unlocked"]
        and is_xp_eligible(str(x["source"]), x.get("verification_level"))
        and (x.get("rarity_percent") is not None or str(x.get("grade") or "").lower() in grade_rank_shelf)
    ]
    rarest_raw.sort(
        key=lambda x: (
            0 if x.get("rarity_percent") is not None else 1,
            float(x["rarity_percent"]) if x.get("rarity_percent") is not None else 101.0,
            grade_rank_shelf.get(str(x.get("grade") or "").lower(), 4),
            int(x["achievement_id"]),
        )
    )
    rarest_unlocks = [_serialize_shelf_item(r) for r in rarest_raw[:6]]

    platforms_by_game_sets: dict[int, set[str]] = {}
    inferred_devices_sets: dict[int, set[str]] = {}
    for row in conn.execute(
        "SELECT game_id, lower(platform) AS plat, extra FROM game_external_ids WHERE platform IS NOT NULL"
    ):
        gid_r = int(row["game_id"])
        plat_r = str(row["plat"])
        platforms_by_game_sets.setdefault(gid_r, set()).add(plat_r)
        dset = inferred_devices_sets.setdefault(gid_r, set())
        if plat_r in ("steam", "epic", "gog"):
            dset.add("pc")
        elif plat_r == "xbox":
            dset.add("xbox")
        elif plat_r == "retroachievements":
            dset.add("retro")
        elif plat_r == "psn":
            psn_plat_str = ""
            if row["extra"]:
                try:
                    ex_obj = json.loads(row["extra"])
                    if isinstance(ex_obj, dict):
                        psn_plat_str = str(ex_obj.get("psn_platform") or "").upper()
                except json.JSONDecodeError:
                    pass
            matched_ps = False
            if "PS5" in psn_plat_str:
                dset.add("ps5")
                matched_ps = True
            if "PS4" in psn_plat_str:
                dset.add("ps4")
                matched_ps = True
            if "PS3" in psn_plat_str:
                dset.add("ps3")
                matched_ps = True
            if "VITA" in psn_plat_str:
                dset.add("psvita")
                matched_ps = True
            if not matched_ps:
                dset.add("ps5")
    for row in conn.execute(
        "SELECT DISTINCT game_id, lower(platform) AS plat FROM achievements "
        "WHERE game_id IS NOT NULL AND platform IS NOT NULL AND trim(platform) != '' AND lower(platform) != 'local'"
    ):
        gid_r = int(row["game_id"])
        plat_r = str(row["plat"])
        platforms_by_game_sets.setdefault(gid_r, set()).add(plat_r)
        dset = inferred_devices_sets.setdefault(gid_r, set())
        if plat_r == "ps4":
            dset.add("ps4")
        elif plat_r == "ps3":
            dset.add("ps3")
        elif plat_r == "xbox":
            dset.add("xbox")
        elif plat_r == "retroachievements":
            dset.add("retro")
        elif plat_r in ("steam", "epic", "gog"):
            dset.add("pc")
    for row in conn.execute("SELECT DISTINCT game_id FROM game_executables WHERE excluded = 0"):
        inferred_devices_sets.setdefault(int(row["game_id"]), set()).add("pc")
    platforms_by_game: dict[int, list[str]] = {
        gid: sort_platforms(list(pset)) for gid, pset in platforms_by_game_sets.items()
    }

    sessions_by_game: dict[int, list[sqlite3.Row]] = {}
    for srow in conn.execute(
        "SELECT game_id, started_at, ended_at, last_seen_at FROM sessions ORDER BY started_at"
    ):
        sessions_by_game.setdefault(int(srow["game_id"]), []).append(srow)

    profile_score = load_profile_score(conn)
    games = []
    playing = []
    total = 0.0
    game_count = 0
    app_count = 0
    hidden_count = 0
    for g in conn.execute(
        "SELECT id, name, icon_path, hero_path, sidebar_icon_path, status, category, hidden, devices, disable_auto_match, user_rating, user_notes FROM games ORDER BY name COLLATE NOCASE"
    ):
        gid = int(g["id"])
        cat = str(g["category"] or "game")
        is_app = cat == "app"
        is_hidden_game = bool(g["hidden"])
        is_excluded = is_app or is_hidden_game
        if is_hidden_game:
            hidden_count += 1
        elif is_app:
            app_count += 1
        else:
            game_count += 1
        icon_route = _local_icon_route(g["icon_path"])
        hero_route = _local_icon_route(g["hero_path"])
        sidebar_icon_route = _local_icon_route(g["sidebar_icon_path"]) or icon_route
        icon_aspect = (
            cached_icon_aspect(icons_dir, g["icon_path"])
            if (icons_dir is not None and g["icon_path"])
            else "square"
        )
        rows = sessions_by_game.get(gid, [])
        if rows:
            inferred_devices_sets.setdefault(gid, set()).add("pc")
        custom_devices: list[str] | None = None
        if g["devices"]:
            try:
                parsed_dev = json.loads(g["devices"])
                if isinstance(parsed_dev, list):
                    custom_devices = sort_devices(parsed_dev)
            except json.JSONDecodeError:
                custom_devices = None
        effective_devices = (
            custom_devices
            if custom_devices is not None
            else sort_devices(inferred_devices_sets.get(gid, set()))
        )
        local_playtime = sum(
            _duration(r["started_at"], r["ended_at"] or r["last_seen_at"]) for r in rows
        )
        g_pt_raw = platform_playtime_with_synced.get(gid, {})
        g_pt_secs = {p: pair[0] for p, pair in g_pt_raw.items()}
        g_pt_after = {
            p: local_seconds_after(rows, pair[1])
            for p, pair in g_pt_raw.items()
            if pair[1]
        }
        playtime, playtime_breakdown = combine_game_playtime(
            local_playtime,
            g_pt_secs,
            combine=combine_pt,
            local_after_sync=g_pt_after,
        )
        if not is_excluded:
            total += playtime
        open_row = next((r for r in rows if r["ended_at"] is None), None)
        last_played = max(
            (r["ended_at"] or r["last_seen_at"] or r["started_at"] for r in rows), default=None
        )
        stale = bool(open_row) and (open_row["last_seen_at"] or open_row["started_at"]) < stale_cutoff
        entry = {
            "id": gid,
            "name": g["name"],
            "icon": icon_route,
            "sidebar_icon": sidebar_icon_route,
            "icon_aspect": icon_aspect,
            "hero_icon": hero_route,
            "status": g["status"],
            "user_rating": g["user_rating"],
            "user_notes": g["user_notes"],
            "category": cat,
            "hidden": is_hidden_game,
            "disable_auto_match": bool(g["disable_auto_match"]),
            "playtime_seconds": round(playtime, 3),
            "local_playtime_seconds": round(local_playtime, 3),
            "playtime_breakdown": playtime_breakdown,
            "session_count": len(rows),
            "unlock_count": unlock_counts.get(gid, 0),
            "achievement_total": def_counts.get(gid, 0),
            "score": profile_score.points_by_game.get(gid, 0),
            "trophy_grades": grades_by_game.get(
                gid, {"platinum": 0, "gold": 0, "silver": 0, "bronze": 0}
            ),
            "platforms": platforms_by_game.get(gid, []),
            "devices": effective_devices,
            "devices_custom": custom_devices is not None,
            "last_played": last_played,
            "playing_now": bool(open_row) and not stale and not is_excluded,
            "playing_device": "PC" if (bool(open_row) and not stale and not is_excluded) else None,
            "open_session_stale": stale,
        }
        games.append(entry)
        if open_row is not None and not stale and not is_excluded:
            status_txt = (
                f"{profile_name} playing {g['name']}"
                if profile_name
                else f"Playing {g['name']}"
            )
            playing.append(
                {
                    "game_id": gid,
                    "name": g["name"],
                    "device": "PC",
                    "source": "pc",
                    "status_text": status_txt,
                    "icon": sidebar_icon_route,
                    "icon_aspect": "square",
                    "started_at": open_row["started_at"],
                    "last_seen_at": open_row["last_seen_at"],
                }
            )

    # Merge live console/cloud presence (e.g. PS5, PS4, Steam Deck) from local cache
    if "PYTEST_CURRENT_TEST" not in os.environ or data_dir_resolved is not None:
        games_by_id = {int(g["id"]): g for g in games}
        local_pc_gids = {int(p["game_id"]) for p in playing if p.get("game_id") is not None}
        for rp in load_live_presence(data_dir_resolved, now=now):
            matched_game = None
            if rp.source == "steam" and rp.external_id:
                matched_game = find_game_by_external_id(conn, "steam", rp.external_id)
            if matched_game is None:
                matched_game = find_game_loose(conn, rp.title)
            mgid = matched_game.id if matched_game is not None else None
            if mgid is not None and mgid in excluded_ids:
                continue
            # Avoid showing the same PC game twice via both local process + Steam cloud
            if rp.source == "steam" and mgid is not None and mgid in local_pc_gids:
                continue
            g_entry = games_by_id.get(mgid) if mgid is not None else None
            disp_name = g_entry["name"] if g_entry is not None else rp.title
            if g_entry is not None and not g_entry["playing_now"]:
                g_entry["playing_now"] = True
                g_entry["playing_device"] = rp.device
            status_txt = (
                f"{profile_name} playing {disp_name} on {rp.device}"
                if profile_name
                else f"Playing {disp_name} on {rp.device}"
            )
            playing.append(
                {
                    "game_id": mgid,
                    "name": disp_name,
                    "device": rp.device,
                    "source": rp.source,
                    "status_text": status_txt,
                    "details": rp.details,
                    "icon": g_entry["sidebar_icon"] if g_entry is not None else None,
                    "icon_aspect": "square",
                    "started_at": rp.started_at,
                    "last_seen_at": to_iso(now),
                }
            )
    collections_list = list_collections(conn)
    cids_by_game: dict[int, list[int]] = {}
    for col in collections_list:
        for member_gid in col.game_ids:
            cids_by_game.setdefault(member_gid, []).append(col.id)
    for g_item in games:
        g_item["collection_ids"] = cids_by_game.get(int(g_item["id"]), [])

    closest_to_mastery = [
        {
            "id": g["id"],
            "name": g["name"],
            "icon": g["sidebar_icon"],
            "icon_aspect": "square",
            "unlock_count": g["unlock_count"],
            "achievement_total": g["achievement_total"],
            "remaining": g["achievement_total"] - g["unlock_count"],
            "completion_percent": round((g["unlock_count"] / g["achievement_total"]) * 100.0, 1),
            "platforms": g["platforms"],
        }
        for g in games
        if g["category"] != "app"
        and not g["hidden"]
        and g["achievement_total"] >= 5
        and 0 < g["unlock_count"] < g["achievement_total"]
        and (g["unlock_count"] / g["achievement_total"]) >= 0.25
    ]
    closest_to_mastery.sort(
        key=lambda x: (-x["completion_percent"], x["remaining"], str(x["name"]).casefold())
    )
    closest_to_mastery = closest_to_mastery[:6]

    almost_platinum = [
        {
            "id": g["id"],
            "name": g["name"],
            "icon": g["sidebar_icon"],
            "icon_aspect": "square",
            "unlock_count": g["unlock_count"],
            "achievement_total": g["achievement_total"],
            "remaining": g["achievement_total"] - g["unlock_count"],
            "completion_percent": round((g["unlock_count"] / g["achievement_total"]) * 100.0, 1),
            "platforms": g["platforms"],
        }
        for g in games
        if g["category"] != "app"
        and not g["hidden"]
        and g["achievement_total"] >= 5
        and 1 <= (g["achievement_total"] - g["unlock_count"]) <= 5
        and g["unlock_count"] > 0
    ]
    almost_platinum.sort(
        key=lambda x: (x["remaining"], -x["completion_percent"], str(x["name"]).casefold())
    )
    almost_platinum = almost_platinum[:6]

    def _build_period_recap(since_dt: datetime, label: str) -> dict[str, Any]:
        since_iso = to_iso(since_dt)
        sess_rows = conn.execute(
            """
            SELECT s.game_id, s.started_at, s.ended_at, s.last_seen_at
            FROM sessions s
            JOIN games g ON g.id = s.game_id
            WHERE g.category = 'game'
              AND g.hidden = 0
              AND coalesce(s.ended_at, s.last_seen_at, s.started_at) >= ?
            """,
            (since_iso,),
        ).fetchall()
        play_by_gid: dict[int, float] = {}
        sess_count = 0
        for sr in sess_rows:
            gid = int(sr["game_id"])
            dur = _duration(sr["started_at"], sr["ended_at"] or sr["last_seen_at"])
            if dur > 0:
                play_by_gid[gid] = play_by_gid.get(gid, 0.0) + dur
                sess_count += 1

        period_unlocks = [
            x
            for x in deduped
            if x["unlocked"]
            and x.get("unlocked_at")
            and str(x["unlocked_at"]) >= since_iso
        ]
        unlocks_by_gid: dict[int, int] = {}
        xp_sum = 0
        plat_sum = 0
        rarest_item: dict[str, Any] | None = None
        for x in period_unlocks:
            if x["game_id"] is not None:
                gid = int(x["game_id"])
                unlocks_by_gid[gid] = unlocks_by_gid.get(gid, 0) + 1
            eligible = is_xp_eligible(str(x["source"]), x.get("verification_level"))
            if eligible:
                xp_val = xp_for_achievement(
                    None if x.get("grade_inferred") else x.get("grade"),
                    x.get("rarity_percent"),
                )
                xp_sum += xp_val
                if str(x.get("grade") or "").lower() == "platinum":
                    plat_sum += 1
                rp = x.get("rarity_percent")
                if rp is not None:
                    if rarest_item is None or float(rp) < float(rarest_item["rarity_percent"]):
                        rarest_item = {
                            "title": x["title"],
                            "game_name": game_names_map.get(int(x["game_id"])) if x["game_id"] is not None else "Global",
                            "rarity_percent": float(rp),
                            "grade": x.get("grade"),
                            "xp": xp_val,
                        }

        involved_gids = set(play_by_gid.keys()) | set(unlocks_by_gid.keys())
        top_games = [
            {
                "game_id": gid,
                "name": game_names_map.get(gid, f"Game #{gid}"),
                "playtime_seconds": round(play_by_gid.get(gid, 0.0), 1),
                "unlocks": unlocks_by_gid.get(gid, 0),
            }
            for gid in involved_gids
            if gid not in excluded_ids
        ]
        top_games.sort(key=lambda g: (-g["unlocks"], -g["playtime_seconds"], str(g["name"]).casefold()))
        return {
            "label": label,
            "since": since_iso,
            "unlocks_count": len(period_unlocks),
            "xp_earned": xp_sum,
            "platinums": plat_sum,
            "sessions_count": sess_count,
            "playtime_seconds": round(sum(play_by_gid.values()), 1),
            "top_games": top_games[:3],
            "rarest_unlock": rarest_item,
        }

    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    recap = {
        "month": _build_period_recap(month_start, now.strftime("%B %Y")),
        "year": _build_period_recap(year_start, now.strftime("%Y")),
    }

    # Profile Stats & Analytics (12-month bar chart, device breakdown, completion avg, streaks)
    month_keys: list[tuple[str, str]] = []
    cy, cm = now.year, now.month
    for _ in range(12):
        dt_m = now.replace(year=cy, month=cm, day=1)
        month_keys.append((f"{cy:04d}-{cm:02d}", dt_m.strftime("%b")))
        cm -= 1
        if cm == 0:
            cm = 12
            cy -= 1
    month_keys.reverse()
    monthly_buckets = {k: {"month": k, "label": lbl, "unlocks": 0, "platinums": 0} for k, lbl in month_keys}
    unlock_days: set[Any] = set()
    for x in deduped:
        if not x.get("unlocked") or not x.get("unlocked_at"):
            continue
        uat = str(x["unlocked_at"])
        mk = uat[:7]
        if mk in monthly_buckets:
            monthly_buckets[mk]["unlocks"] += 1
            if str(x.get("grade") or "").lower() == "platinum":
                monthly_buckets[mk]["platinums"] += 1
        try:
            unlock_days.add(from_iso(uat).date())
        except ValueError:
            pass

    sorted_days = sorted(unlock_days)
    longest_streak = 0
    run_len = 0
    prev_day = None
    for d in sorted_days:
        if prev_day is not None and (d - prev_day).days == 1:
            run_len += 1
        else:
            run_len = 1
        if run_len > longest_streak:
            longest_streak = run_len
        prev_day = d
    today_utc = now.date()
    current_streak = 0
    cursor_day = today_utc if today_utc in unlock_days else (today_utc - timedelta(days=1))
    while cursor_day in unlock_days:
        current_streak += 1
        cursor_day = cursor_day - timedelta(days=1)

    started_pcts = [
        (g["unlock_count"] / g["achievement_total"]) * 100.0
        for g in games
        if g["category"] != "app"
        and not g["hidden"]
        and g["achievement_total"] > 0
        and g["unlock_count"] > 0
    ]
    avg_comp = round(sum(started_pcts) / len(started_pcts), 1) if started_pcts else 0.0

    dev_totals: dict[str, dict[str, Any]] = {}
    dev_label_map = {
        "pc": "PC",
        "ps5": "PS5",
        "ps4": "PS4",
        "ps3": "PS3",
        "psvita": "PS Vita",
        "xbox": "Xbox",
        "switch": "Switch",
        "steam_deck": "Steam Deck",
        "mobile": "Mobile",
        "retro": "Retro",
    }
    for g in games:
        if g["category"] == "app" or g["hidden"]:
            continue
        g_devs = g.get("devices") or ["pc"]
        primary_dev = dev_label_map.get(str(g_devs[0]).lower(), str(g_devs[0]).upper())
        dbuck = dev_totals.setdefault(primary_dev, {"device": primary_dev, "games": 0, "hours": 0.0, "unlocks": 0})
        dbuck["games"] += 1
        dbuck["hours"] += float(g.get("playtime_seconds") or 0.0) / 3600.0
        dbuck["unlocks"] += int(g.get("unlock_count") or 0)
    by_device = sorted(
        [
            {
                "device": v["device"],
                "games": v["games"],
                "hours": round(v["hours"], 1),
                "unlocks": v["unlocks"],
            }
            for v in dev_totals.values()
            if v["hours"] > 0 or v["unlocks"] > 0
        ],
        key=lambda x: (-x["hours"], -x["unlocks"], x["device"]),
    )[:6]

    analytics = {
        "monthly_unlocks": [monthly_buckets[k] for k, _ in month_keys],
        "by_device": by_device,
        "avg_completion_percent": avg_comp,
        "started_games": len(started_pcts),
        "completed_games": profile_score.completed_games,
        "current_streak_days": current_streak,
        "longest_streak_days": longest_streak,
    }

    return {
        "generated_at": to_iso(now),
        "mode": "portable" if is_portable() else "installed",
        "profile_name": profile_name,
        "game_count": game_count,
        "app_count": app_count,
        "hidden_count": hidden_count,
        "total_playtime_seconds": round(total, 3),
        "total_unlocks": total_unlocks,
        "total_definitions": total_definitions,
        "trophy_grades": trophy_grades,
        "profile_score": profile_score.to_dict(),
        "recap": recap,
        "analytics": analytics,
        "pinned_showcase": pinned_showcase,
        "hunting_targets": hunting_targets,
        "rarest_unlocks": rarest_unlocks,
        "closest_to_mastery": closest_to_mastery,
        "almost_platinum": almost_platinum,
        "collections": [
            {
                "id": c.id,
                "name": c.name,
                "color": c.color,
                "game_ids": list(c.game_ids),
            }
            for c in collections_list
        ],
        "recent_unlocks": recent_unlocks,
        "games": games,
        "playing_now": playing,
    }


def build_sessions(
    conn: sqlite3.Connection, *, days: int, limit: int, clock: Clock = utc_now
) -> dict[str, Any]:
    since = to_iso(clock() - timedelta(days=days))
    rows = conn.execute(
        """
        SELECT s.id, s.game_id, g.name, s.started_at, s.ended_at, s.last_seen_at, s.end_reason
        FROM sessions s JOIN games g ON g.id = s.game_id
        WHERE g.hidden = 0 AND coalesce(s.ended_at, s.last_seen_at, s.started_at) >= ?
        ORDER BY s.started_at DESC, s.id DESC
        LIMIT ?
        """,
        (since, limit),
    ).fetchall()
    return {
        "since": since,
        "sessions": [
            {
                "id": r["id"],
                "game_id": r["game_id"],
                "name": r["name"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "last_seen_at": r["last_seen_at"],
                "end_reason": r["end_reason"],
                "duration_seconds": round(
                    _duration(r["started_at"], r["ended_at"] or r["last_seen_at"]), 3
                ),
            }
            for r in rows
        ],
    }


def _local_icon_route(relpath: str | None) -> str | None:
    if not relpath or relpath == "none" or not is_safe_cached_relpath(relpath):
        return None
    return f"/api/icons/{relpath}"


def build_achievements(
    conn: sqlite3.Connection,
    *,
    game_id: int | None = None,
    global_only: bool = False,
    source: str | None = None,
    platform: str | None = None,
    status: str | None = None,
    grade: str | None = None,
    hidden: str | None = None,
    group: str | None = None,
    search: str | None = None,
    sort: str = "default",
    offset: int = 0,
    limit: int | None = None,
) -> dict[str, Any]:
    game_names = {int(r["id"]): r["name"] for r in conn.execute("SELECT id, name FROM games")}
    hidden_game_ids = {int(r[0]) for r in conn.execute("SELECT id FROM games WHERE hidden = 1")}
    unlocks = list_unlocks(conn, game_id=None if global_only else game_id)
    if global_only:
        unlocks = [u for u in unlocks if u.game_id is None]
    elif game_id is None and hidden_game_ids:
        unlocks = [u for u in unlocks if u.game_id is None or u.game_id not in hidden_game_ids]
    unlock_by_aid = {u.achievement_id: u for u in unlocks}
    unlocked_rule_keys = {
        (u.game_id, u.key) for u in unlocks if u.source == "tracker_auto"
    }
    counts_by_source: dict[str, int] = {}
    counts_by_grade: dict[str, int] = {"platinum": 0, "gold": 0, "silver": 0, "bronze": 0}
    for u in unlocks:
        counts_by_source[u.source] = counts_by_source.get(u.source, 0) + 1
        if u.grade and u.grade.lower() in counts_by_grade:
            counts_by_grade[u.grade.lower()] += 1

    # Full achievement catalog (deduplicated across platforms in unified view;
    # exact raw rows when filtering to one specific platform).
    where_clauses: list[str] = []
    cat_params: list[Any] = []
    if global_only:
        where_clauses.append("a.game_id IS NULL")
    elif game_id is not None:
        where_clauses.append("a.game_id = ?")
        cat_params.append(game_id)
    else:
        where_clauses.append("(a.game_id IS NULL OR coalesce(g.hidden, 0) = 0)")
    if source and source != "all":
        where_clauses.append("a.source = ?")
        cat_params.append(source)
    single_platform = bool(platform and platform != "all")
    if single_platform:
        where_clauses.append("lower(coalesce(a.platform, '')) = ?")
        cat_params.append(platform.strip().lower())

    where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    base_from = """
        FROM achievements a
        LEFT JOIN games g ON g.id = a.game_id
        LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
    """
    cat_sql = (
        """
        SELECT a.id AS achievement_id, a.game_id, g.name AS game_name, a.key, a.title, a.description,
               a.how_to_earn, a.how_to_earn_source,
               a.progress_current, a.progress_target, a.progress_unit,
               a.group_id, a.group_name, a.is_dlc,
               a.source, a.platform, a.grade, a.rarity_percent, a.icon_path, a.icon_locked_path,
               a.is_hidden, a.missable, a.hint_tags, a.pinned, a.pinned_at,
               a.hunting, a.hunting_at,
               u.unlocked_at, u.verification_level, u.origin
        """
        + base_from
        + where_sql
        + " ORDER BY a.game_id, a.id"
    )
    raw_rows = conn.execute(cat_sql, cat_params).fetchall()
    hint_tiers = available_hint_tiers_by_achievement(conn, [int(r["achievement_id"]) for r in raw_rows])

    prepared: list[dict[str, Any]] = []
    for r in raw_rows:
        aid = int(r["achievement_id"])
        is_unlocked = r["unlocked_at"] is not None
        try:
            tags = json.loads(r["hint_tags"]) if r["hint_tags"] else []
        except json.JSONDecodeError:
            tags = []
        tiers_avail = list(hint_tiers.get(aid, []))
        if r["source"] == "tracker_auto":
            for bt in (1, 2):
                if bt not in tiers_avail:
                    tiers_avail.append(bt)
            tiers_avail.sort()
        prepared.append(
            {
                "achievement_id": aid,
                "game_id": int(r["game_id"]) if r["game_id"] is not None else None,
                "game_name": r["game_name"],
                "key": r["key"],
                "title": r["title"],
                "description": r["description"],
                "how_to_earn": r["how_to_earn"],
                "how_to_earn_source": r["how_to_earn_source"],
                "progress_current": r["progress_current"],
                "progress_target": r["progress_target"],
                "progress_unit": r["progress_unit"],
                "group_id": r["group_id"],
                "group_name": r["group_name"],
                "is_dlc": bool(r["is_dlc"]),
                "source": r["source"],
                "platform": r["platform"],
                "grade": r["grade"],
                "rarity_percent": r["rarity_percent"],
                "icon_path": r["icon_path"],
                "icon_locked_path": r["icon_locked_path"],
                "is_hidden": bool(r["is_hidden"]),
                "missable": bool(r["missable"]),
                "hint_tags": tags if isinstance(tags, list) else [],
                "hint_tiers_available": tiers_avail,
                "pinned": bool(r["pinned"]),
                "pinned_at": r["pinned_at"],
                "hunting": bool(r["hunting"]),
                "hunting_at": r["hunting_at"],
                "unlocked": is_unlocked,
                "unlocked_at": r["unlocked_at"],
                "verification_level": r["verification_level"],
                "origin": r["origin"],
            }
        )

    if single_platform:
        # Preserve exact per-platform rows & unlock state while still tagging all sibling
        # platforms that share the same official achievement (e.g., Steam + PSN + Xbox + Epic).
        sibling_plats: dict[tuple[int, str], set[str]] = {}
        sibling_unlocked: dict[tuple[int, str], set[str]] = {}
        game_ids_in_scope = sorted(
            {
                int(p_item["game_id"])
                for p_item in prepared
                if p_item["source"] == "platform_import" and p_item["game_id"] is not None
            }
        )
        if game_ids_in_scope:
            placeholders = ",".join("?" for _ in game_ids_in_scope)
            for srow in conn.execute(
                f"""
                SELECT a.game_id, a.title, lower(a.platform) AS plat, u.unlocked_at
                FROM achievements a
                LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
                WHERE a.source = 'platform_import'
                  AND a.platform IS NOT NULL AND trim(a.platform) != ''
                  AND a.game_id IN ({placeholders})
                """,
                game_ids_in_scope,
            ):
                nt = normalize_achievement_title(str(srow["title"] or ""))
                if not nt:
                    continue
                skey = (int(srow["game_id"]), nt)
                sp = str(srow["plat"]).strip().lower()
                sibling_plats.setdefault(skey, set()).add(sp)
                if srow["unlocked_at"] is not None:
                    sibling_unlocked.setdefault(skey, set()).add(sp)
        # Collapse multi-generation stacks within the filtered platform (e.g. PS4 + PS5 PSN lists)
        # while still attaching sibling platform tags (e.g. Steam + PSN).
        unified = deduplicate_catalog_rows(prepared)
        for p_item in unified:
            plat = (str(p_item["platform"] or "").strip().lower()) or None
            if p_item["source"] == "platform_import" and p_item["game_id"] is not None and plat:
                skey = (int(p_item["game_id"]), normalize_achievement_title(str(p_item["title"] or "")))
                p_item["platforms"] = sort_platforms(list(sibling_plats.get(skey, {plat})))
                p_item["unlocked_platforms"] = sort_platforms(list(sibling_unlocked.get(skey, set())))
            else:
                p_item["platforms"] = [plat] if plat else []
                p_item["unlocked_platforms"] = [plat] if (plat and p_item["unlocked"]) else []
    else:
        unified = deduplicate_catalog_rows(prepared)

    # Recompute source/grade counts from the deduplicated view (consistent with summary!)
    counts_by_source = {}
    counts_by_grade = {"platinum": 0, "gold": 0, "silver": 0, "bronze": 0}
    for u_item in unified:
        if u_item["unlocked"]:
            src_k = str(u_item["source"])
            counts_by_source[src_k] = counts_by_source.get(src_k, 0) + 1
            g_k = str(u_item["grade"]).lower() if u_item.get("grade") else ""
            if g_k in counts_by_grade:
                counts_by_grade[g_k] += 1

    # Build per-group summary (Base Game vs DLC / Chapters) when inspecting a single game
    groups_summary: list[dict[str, Any]] = []
    if game_id is not None:
        grp_buckets: dict[str, dict[str, Any]] = {}
        for u_item in unified:
            raw_gid_s = str(u_item.get("group_id") or "").strip()
            is_dlc_flag = bool(u_item.get("is_dlc"))
            if not raw_gid_s:
                raw_gid_s = "default"
                is_dlc_flag = False
            g_label = (
                "Base Game"
                if raw_gid_s.lower() == "default"
                else (str(u_item.get("group_name") or "").strip() or f"DLC {raw_gid_s}")
            )
            bucket = grp_buckets.get(raw_gid_s)
            if bucket is None:
                bucket = {
                    "id": raw_gid_s,
                    "name": g_label,
                    "is_dlc": is_dlc_flag,
                    "unlocked": 0,
                    "total": 0,
                }
                grp_buckets[raw_gid_s] = bucket
            bucket["total"] += 1
            if u_item["unlocked"]:
                bucket["unlocked"] += 1
        if any(b["is_dlc"] for b in grp_buckets.values()):
            groups_summary = sorted(
                grp_buckets.values(),
                key=lambda b: (0 if not b["is_dlc"] else 1, str(b["id"])),
            )

    # Apply status, grade, hidden, group & search filters AFTER cross-platform merge (so unlocking on PSN marks unified card unlocked!)
    filtered = unified
    if status == "unlocked":
        filtered = [x for x in filtered if x["unlocked"]]
    elif status == "locked":
        filtered = [x for x in filtered if not x["unlocked"]]
    if grade and grade not in ("all", ""):
        want_grade = grade.strip().lower()
        filtered = [x for x in filtered if str(x.get("grade") or "").strip().lower() == want_grade]
    if hidden == "hidden":
        filtered = [x for x in filtered if bool(x.get("is_hidden"))]
    elif hidden == "visible":
        filtered = [x for x in filtered if not bool(x.get("is_hidden"))]
    elif hidden == "missable":
        filtered = [x for x in filtered if bool(x.get("missable"))]
    if group and group not in ("all", ""):
        want_grp = group.strip()
        if want_grp.lower() == "base":
            filtered = [x for x in filtered if not bool(x.get("is_dlc"))]
        elif want_grp.lower() == "dlc":
            filtered = [x for x in filtered if bool(x.get("is_dlc"))]
        else:
            filtered = [
                x
                for x in filtered
                if str(x.get("group_id") or "default").strip().lower() == want_grp.lower()
            ]
    if search and search.strip():
        needle = search.strip().casefold()
        filtered = [
            x
            for x in filtered
            if needle in str(x["title"] or "").casefold()
            or needle in str(x["description"] or "").casefold()
            or needle in str(x["game_name"] or "").casefold()
        ]

    grade_rank = {"platinum": 0, "gold": 1, "silver": 2, "bronze": 3}
    if sort == "rarity":
        filtered.sort(
            key=lambda x: (
                0 if x.get("rarity_percent") is not None else 1,
                float(x["rarity_percent"]) if x.get("rarity_percent") is not None else 101.0,
                grade_rank.get(str(x["grade"] or "").lower(), 4),
                0 if x["unlocked"] else 1,
                str(x["title"] or "").casefold(),
                int(x["achievement_id"]),
            )
        )
    elif sort == "common":
        filtered.sort(
            key=lambda x: (
                0 if x.get("rarity_percent") is not None else 1,
                -float(x["rarity_percent"]) if x.get("rarity_percent") is not None else 1.0,
                -grade_rank.get(str(x["grade"] or "").lower(), -1),
                str(x["title"] or "").casefold(),
                int(x["achievement_id"]),
            )
        )
    elif sort == "grade":
        filtered.sort(
            key=lambda x: (
                grade_rank.get(str(x["grade"] or "").lower(), 4),
                0 if x["unlocked"] else 1,
                str(x["title"] or "").casefold(),
                int(x["achievement_id"]),
            )
        )
    elif sort == "title":
        filtered.sort(key=lambda x: (str(x["title"] or "").casefold(), int(x["achievement_id"])))
    elif sort == "locked":
        filtered.sort(
            key=lambda x: (
                0 if not x["unlocked"] else 1,
                str(x["title"] or "").casefold(),
                int(x["achievement_id"]),
            )
        )
    elif sort == "recent":
        unlocked_part = [x for x in filtered if x["unlocked"]]
        locked_part = [x for x in filtered if not x["unlocked"]]
        unlocked_part.sort(
            key=lambda x: (str(x["unlocked_at"] or ""), int(x["achievement_id"])),
            reverse=True,
        )
        locked_part.sort(
            key=lambda x: (
                int(x["game_id"]) if x["game_id"] is not None else -1,
                0 if str(x.get("platform") or "").strip().lower() == "psn" else 1,
                0 if str(x.get("grade") or "").strip().lower() == "platinum" else 1,
                int(x["achievement_id"]),
            )
        )
        filtered = unlocked_part + locked_part
    else:
        def _psn_trophy_num(item: Mapping[str, Any]) -> int:
            raw_key = str(item.get("key") or "")
            if raw_key.lower().startswith("psn_") and "_" in raw_key:
                tail = raw_key.rsplit("_", 1)[-1]
                if tail.isdigit():
                    return int(tail)
            return 999999

        if game_id is not None:
            # Exact PSN / Original catalog order: Base Game (Platinum #0 -> trophyId) first,
            # followed by each DLC / Chapter group in official order.
            filtered.sort(
                key=lambda x: (
                    1 if bool(x.get("is_dlc")) else 0,
                    str(x.get("group_id") or "default"),
                    0 if str(x.get("platform") or "").strip().lower() == "psn" else 1,
                    0 if str(x.get("grade") or "").strip().lower() == "platinum" else 1,
                    _psn_trophy_num(x),
                    int(x["achievement_id"]),
                )
            )
        else:
            unlocked_part = [x for x in filtered if x["unlocked"]]
            locked_part = [x for x in filtered if not x["unlocked"]]
            unlocked_part.sort(
                key=lambda x: (str(x["unlocked_at"] or ""), int(x["achievement_id"])),
                reverse=True,
            )
            locked_part.sort(
                key=lambda x: (
                    int(x["game_id"]) if x["game_id"] is not None else -1,
                    0 if str(x.get("platform") or "").strip().lower() == "psn" else 1,
                    0 if str(x.get("grade") or "").strip().lower() == "platinum" else 1,
                    _psn_trophy_num(x),
                    int(x["achievement_id"]),
                )
            )
            filtered = unlocked_part + locked_part

    catalog_total = len(filtered)
    sliced = filtered[offset : offset + limit] if limit is not None else filtered

    catalog = []
    for r in sliced:
        is_unlocked = bool(r["unlocked"])
        chosen_icon = (
            _local_icon_route(r.get("icon_path"))
            if is_unlocked
            else (_local_icon_route(r.get("icon_locked_path")) or _local_icon_route(r.get("icon_path")))
        )
        catalog.append(
            {
                "achievement_id": int(r["achievement_id"]),
                "game_id": r["game_id"],
                "game_name": r["game_name"],
                "key": r["key"],
                "title": r["title"],
                "description": r["description"],
                "how_to_earn": r.get("how_to_earn"),
                "how_to_earn_source": r.get("how_to_earn_source"),
                "progress_current": (
                    float(r["progress_target"])
                    if (is_unlocked and r.get("progress_target") is not None and float(r["progress_target"]) > 0)
                    else (float(r["progress_current"]) if r.get("progress_current") is not None else (1.0 if is_unlocked else 0.0))
                ),
                "progress_target": (
                    float(r["progress_target"])
                    if (r.get("progress_target") is not None and float(r["progress_target"]) > 0)
                    else 1.0
                ),
                "progress_unit": r.get("progress_unit"),
                "progress_has_counter": bool(
                    r.get("progress_target") is not None and float(r["progress_target"]) > 1
                ),
                "progress_fraction": (
                    1.0
                    if is_unlocked
                    else (
                        round(
                            max(0.0, min(1.0, float(r.get("progress_current") or 0.0) / float(r["progress_target"]))),
                            4,
                        )
                        if (r.get("progress_target") is not None and float(r["progress_target"]) > 0)
                        else 0.0
                    )
                ),
                "group_id": r.get("group_id") or "default",
                "group_name": (
                    "Base Game"
                    if str(r.get("group_id") or "default").lower() == "default"
                    else (r.get("group_name") or f"DLC {r.get('group_id')}")
                ),
                "is_dlc": bool(r.get("is_dlc")),
                "source": r["source"],
                "platform": r["platform"],
                "platforms": r.get("platforms", []),
                "unlocked_platforms": r.get("unlocked_platforms", []),
                "grade": r["grade"],
                "grade_inferred": bool(r.get("grade_inferred")),
                "rarity_percent": r.get("rarity_percent"),
                "xp": (
                    0
                    if (is_unlocked and not is_xp_eligible(str(r["source"]), r.get("verification_level")))
                    else xp_for_achievement(None if r.get("grade_inferred") else r["grade"], r.get("rarity_percent"))
                ),
                "icon": chosen_icon,
                "is_hidden": bool(r["is_hidden"]),
                "missable": bool(r["missable"]),
                "hint_tags": r["hint_tags"],
                "hint_tiers_available": r["hint_tiers_available"],
                "pinned": bool(r.get("pinned")),
                "hunting": bool(r.get("hunting")),
                "unlocked": is_unlocked,
                "unlocked_at": r["unlocked_at"],
                "verification_level": r["verification_level"],
                "origin": r["origin"],
            }
        )

    facts = load_session_facts(conn)
    if global_only:
        target_ids: list[int] = []
    elif game_id is not None:
        target_ids = [game_id]
    else:
        target_ids = sorted(gid for gid in game_names.keys() if gid not in hidden_game_ids)
    raw_progress = compute_rule_progress(load_default_rules(), facts, game_ids=target_ids)
    progress = []
    for p in raw_progress:
        if global_only and p.game_id is not None:
            continue
        if game_id is not None and p.game_id != game_id:
            continue
        progress.append(
            {
                "game_id": p.game_id,
                "game_name": game_names.get(p.game_id) if p.game_id is not None else None,
                "key": p.rule.key,
                "title": p.rule.title,
                "description": p.rule.description,
                "current": p.current,
                "target": p.target,
                "unit": p.unit,
                "fraction": round(p.fraction, 4),
                "satisfied": p.satisfied,
                "unlocked": (p.game_id, p.rule.key) in unlocked_rule_keys,
            }
        )
    # Keep progress payload concise when viewing all 300+ games at once
    if limit is not None and game_id is None and not global_only:
        progress.sort(key=lambda p: (bool(p["unlocked"]), -float(p["fraction"])))
        progress = progress[:60]

    hunter_summary: dict[str, Any] | None = None
    if game_id is not None:
        locked_pool = [x for x in unified if not x.get("unlocked")]
        if locked_pool:
            def _hunter_brief(item: Mapping[str, Any]) -> dict[str, Any]:
                return {
                    "achievement_id": int(item["achievement_id"]),
                    "title": item["title"],
                    "is_hidden": bool(item.get("is_hidden")),
                    "missable": bool(item.get("missable")),
                    "hunting": bool(item.get("hunting")),
                    "grade": item.get("grade"),
                    "rarity_percent": item.get("rarity_percent"),
                }

            missable_locked = [_hunter_brief(x) for x in locked_pool if x.get("missable")]
            hunting_locked = [_hunter_brief(x) for x in locked_pool if x.get("hunting")]
            non_plat_locked = [
                x for x in locked_pool if str(x.get("grade") or "").lower() != "platinum"
            ]
            grade_ease = {"bronze": 0, "silver": 1, "gold": 2, "platinum": 3}
            non_plat_locked.sort(
                key=lambda x: (
                    0 if x.get("rarity_percent") is not None else 1,
                    -(float(x["rarity_percent"]) if x.get("rarity_percent") is not None else -1.0),
                    grade_ease.get(str(x.get("grade") or "").lower(), 2),
                    1 if x.get("is_hidden") else 0,
                    str(x.get("title") or "").casefold(),
                )
            )
            hunter_summary = {
                "locked_count": len(locked_pool),
                "missable_locked": missable_locked[:12],
                "hunting_locked": hunting_locked[:12],
                "suggested_next": [_hunter_brief(x) for x in non_plat_locked[:5]],
            }

    return {
        "counts_by_source": counts_by_source,
        "counts_by_grade": counts_by_grade,
        "groups": groups_summary,
        "hunter_summary": hunter_summary,
        "catalog_total": catalog_total,
        "offset": offset,
        "has_more": (offset + len(catalog)) < catalog_total,
        "unlocks": (
            []
            if limit is not None
            else [
                {
                    "achievement_id": u.achievement_id,
                    "game_id": u.game_id,
                    "game_name": u.game_name,
                    "key": u.key,
                    "title": u.title,
                    "description": u.description,
                    "source": u.source,
                    "platform": u.platform,
                    "grade": u.grade,
                    "icon": _local_icon_route(u.icon_path),
                    "verification_level": u.verification_level,
                    "origin": u.origin,
                    "unlocked_at": u.unlocked_at,
                }
                for u in unlocks
            ]
        ),
        "catalog": catalog,
        "progress": progress,
    }


def build_timeline(
    conn: sqlite3.Connection,
    *,
    grade: str | None = None,
    game_id: int | None = None,
    limit: int = 120,
    offset: int = 0,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Build a chronological Trophy Timeline feed grouped by month/year."""
    excluded_ids = {
        int(r[0])
        for r in conn.execute(
            "SELECT id FROM games WHERE category = 'app' OR coalesce(hidden, 0) = 1"
        )
    }
    game_names = {int(r["id"]): str(r["name"]) for r in conn.execute("SELECT id, name FROM games")}
    deduped = load_deduplicated_achievements(conn, game_id=game_id)
    grade_f = (grade or "").strip().lower()
    valid_grades = {"platinum", "gold", "silver", "bronze"}

    unlocked_items: list[dict[str, Any]] = []
    platinum_count = 0
    for item in deduped:
        gid = int(item["game_id"]) if item.get("game_id") is not None else None
        if gid is not None and gid in excluded_ids:
            continue
        if not item.get("unlocked") or not item.get("unlocked_at"):
            continue
        g_eff = str(item.get("grade") or "").strip().lower()
        if g_eff == "platinum":
            platinum_count += 1
        if grade_f in valid_grades and g_eff != grade_f:
            continue
        unlocked_items.append(item)

    unlocked_items.sort(
        key=lambda x: (str(x["unlocked_at"]), int(x["achievement_id"])),
        reverse=True,
    )
    total = len(unlocked_items)
    sliced = unlocked_items[offset : offset + limit]

    entries: list[dict[str, Any]] = []
    for r in sliced:
        gid = int(r["game_id"]) if r.get("game_id") is not None else None
        uat = str(r["unlocked_at"])
        month_key = uat[:7]
        try:
            month_label = from_iso(uat).strftime("%B %Y")
        except ValueError:
            month_label = month_key
        entries.append(
            {
                "achievement_id": int(r["achievement_id"]),
                "game_id": gid,
                "game_name": game_names.get(gid) if gid is not None else "Global",
                "key": r.get("key"),
                "title": r["title"],
                "description": r.get("description"),
                "how_to_earn": r.get("how_to_earn"),
                "how_to_earn_source": r.get("how_to_earn_source"),
                "source": r["source"],
                "platform": r.get("platform"),
                "platforms": r.get("platforms", []),
                "unlocked_platforms": r.get("unlocked_platforms", []),
                "grade": r.get("grade"),
                "grade_inferred": bool(r.get("grade_inferred")),
                "rarity_percent": r.get("rarity_percent"),
                "xp": (
                    xp_for_achievement(None if r.get("grade_inferred") else r.get("grade"), r.get("rarity_percent"))
                    if is_xp_eligible(str(r["source"]), r.get("verification_level"))
                    else 0
                ),
                "icon": _local_icon_route(r.get("icon_path")),
                "unlocked": True,
                "unlocked_at": uat,
                "verification_level": r.get("verification_level"),
                "origin": r.get("origin"),
                "is_hidden": bool(r.get("is_hidden")),
                "missable": bool(r.get("missable")),
                "pinned": bool(r.get("pinned")),
                "month_key": month_key,
                "month_label": month_label,
            }
        )

    return {
        "generated_at": to_iso(clock()),
        "total": total,
        "platinum_count": platinum_count,
        "offset": offset,
        "has_more": (offset + len(entries)) < total,
        "items": entries,
    }


def build_v1_games(
    conn: sqlite3.Connection,
    *,
    platform: str | None = None,
    external_id: str | None = None,
    name: str | None = None,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Stable read-only integration payload for external launchers (Playnite, Heroic, OBS)."""
    summary = build_summary(conn, clock=clock)
    ext_map: dict[int, dict[str, str]] = {}
    for row in conn.execute(
        "SELECT game_id, lower(platform) AS plat, external_id FROM game_external_ids ORDER BY plat, external_id"
    ):
        ext_map.setdefault(int(row["game_id"]), {})[str(row["plat"])] = str(row["external_id"])

    plat_filter = platform.strip().lower() if platform and platform.strip() else None
    ext_filter = external_id.strip() if external_id and external_id.strip() else None
    name_filter = name.strip().casefold() if name and name.strip() else None

    games_out: list[dict[str, Any]] = []
    for g in summary["games"]:
        if g.get("hidden"):
            continue
        gid = int(g["id"])
        ext_ids = ext_map.get(gid, {})
        if plat_filter and plat_filter not in ext_ids:
            continue
        if ext_filter:
            if plat_filter:
                if ext_ids.get(plat_filter) != ext_filter:
                    continue
            elif ext_filter not in ext_ids.values():
                continue
        if name_filter and name_filter not in str(g["name"]).casefold():
            continue
        total_a = int(g.get("achievement_total") or 0)
        unlocked_a = int(g.get("unlock_count") or 0)
        pct = round((unlocked_a / total_a) * 100.0, 2) if total_a > 0 else 0.0
        games_out.append(
            {
                "id": gid,
                "name": g["name"],
                "icon": g.get("icon"),
                "external_ids": ext_ids,
                "playtime_seconds": g["playtime_seconds"],
                "session_count": g["session_count"],
                "unlock_count": unlocked_a,
                "achievement_total": total_a,
                "completion_percent": pct,
                "playing_now": g["playing_now"],
                "last_played": g["last_played"],
            }
        )
    return {
        "api_version": 1,
        "generated_at": summary["generated_at"],
        "games": games_out,
    }


def build_v1_game_achievements(
    conn: sqlite3.Connection, game_id: int, *, clock: Clock = utc_now
) -> dict[str, Any] | None:
    """Stable read-only achievement catalog + unlocks for one game (or None if missing)."""
    v1_games = build_v1_games(conn, clock=clock)["games"]
    game = next((g for g in v1_games if g["id"] == game_id), None)
    if game is None:
        return None
    ach = build_achievements(conn, game_id=game_id)
    return {
        "api_version": 1,
        "game": game,
        "counts_by_source": ach["counts_by_source"],
        "counts_by_grade": ach["counts_by_grade"],
        "achievements": ach["catalog"],
    }


def build_v1_events(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    limit: int = 50,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Read-only live unlock event feed for real-time toasts & external launchers."""
    params: list[Any] = []
    where = " WHERE (a.game_id IS NULL OR coalesce(g.hidden, 0) = 0)"
    if since and since.strip():
        clean_since = to_iso(from_iso(since.strip()))
        where += " AND u.recorded_at > ?"
        params.append(clean_since)
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT a.id, a.game_id, g.name AS game_name, a.key, a.title, a.description,
               a.how_to_earn, a.how_to_earn_source,
               a.progress_current, a.progress_target, a.progress_unit,
               a.source, a.platform, a.grade, a.rarity_percent, a.icon_path,
               u.unlocked_at, u.recorded_at, u.verification_level, u.origin
        FROM achievement_unlocks u
        JOIN achievements a ON a.id = u.achievement_id
        LEFT JOIN games g ON g.id = a.game_id
        {where}
        ORDER BY u.recorded_at ASC, a.id ASC
        LIMIT ?
        """,
        params,
    ).fetchall()
    event_gids = sorted(
        {
            int(r["game_id"])
            for r in rows
            if r["source"] in ("platform_import", "game_connector") and r["game_id"] is not None
        }
    )
    event_plats_map: dict[tuple[int, str], set[str]] = {}
    event_grade_map: dict[tuple[int, str], str] = {}
    _ev_grade_rank = {"platinum": 0, "gold": 1, "silver": 2, "bronze": 3}
    if event_gids:
        placeholders = ",".join("?" for _ in event_gids)
        for prow in conn.execute(
            f"""
            SELECT game_id, title, lower(platform) AS plat, lower(grade) AS grade
            FROM achievements
            WHERE source = 'platform_import'
              AND platform IS NOT NULL AND trim(platform) != ''
              AND game_id IN ({placeholders})
            """,
            event_gids,
        ):
            nt = normalize_achievement_title(str(prow["title"] or ""))
            if not nt:
                continue
            ekey = (int(prow["game_id"]), nt)
            event_plats_map.setdefault(ekey, set()).add(str(prow["plat"]))
            gr = str(prow["grade"] or "").strip().lower()
            if gr in _ev_grade_rank:
                prev = event_grade_map.get(ekey)
                if prev is None or _ev_grade_rank[gr] < _ev_grade_rank[prev]:
                    event_grade_map[ekey] = gr

    events = []
    for r in rows:
        plat = (str(r["platform"] or "").strip().lower()) or None
        gid = int(r["game_id"]) if r["game_id"] is not None else None
        raw_grade_for_xp = effective_grade_val = r["grade"]
        if r["source"] in ("platform_import", "game_connector") and gid is not None:
            skey = (gid, normalize_achievement_title(str(r["title"] or "")))
            raw_plats = event_plats_map.get(skey, {plat} if (plat and plat != "local") else set())
            plats = sort_platforms(list(raw_plats))
            if not raw_grade_for_xp and skey in event_grade_map:
                raw_grade_for_xp = event_grade_map[skey]
        else:
            plats = [plat] if plat else []
        effective_grade_val, grade_inferred = effective_grade(raw_grade_for_xp, r["rarity_percent"])
        events.append(
            {
                "achievement_id": int(r["id"]),
                "game_id": gid,
                "game_name": r["game_name"],
                "key": r["key"],
                "title": r["title"],
                "description": r["description"],
                "how_to_earn": r["how_to_earn"],
                "how_to_earn_source": r["how_to_earn_source"],
                "progress_current": r["progress_current"],
                "progress_target": r["progress_target"],
                "progress_unit": r["progress_unit"],
                "source": r["source"],
                "platform": r["platform"],
                "platforms": plats,
                "grade": effective_grade_val,
                "grade_inferred": grade_inferred,
                "rarity_percent": r["rarity_percent"],
                "xp": (
                    xp_for_achievement(raw_grade_for_xp, r["rarity_percent"])
                    if is_xp_eligible(str(r["source"]), r["verification_level"])
                    else 0
                ),
                "icon": _local_icon_route(r["icon_path"]),
                "unlocked_at": r["unlocked_at"],
                "recorded_at": r["recorded_at"],
                "verification_level": r["verification_level"],
                "origin": r["origin"],
            }
        )
    cursor = events[-1]["recorded_at"] if events else (since.strip() if since and since.strip() else to_iso(clock()))
    return {
        "api_version": 1,
        "generated_at": to_iso(clock()),
        "cursor": cursor,
        "events": events,
    }


def build_running_suggestions(
    conn: sqlite3.Connection,
    provider: ProcessProvider,
    *,
    extra_folders: list[str] | None = None,
) -> dict[str, Any]:
    """Read-only snapshot of unregistered running games inside known library roots."""
    roots: list[Path] = []
    seen: set[str] = set()

    def _add_root(p: Path) -> None:
        key = str(p).casefold()
        if key and key not in seen:
            seen.add(key)
            roots.append(p)

    for folder in extra_folders or []:
        clean = folder.strip()
        if clean:
            _add_root(Path(clean))
    for lib in steam_library_paths():
        _add_root(lib / "steamapps" / "common")
    for row in conn.execute(
        "SELECT DISTINCT install_dir FROM game_executables WHERE install_dir IS NOT NULL"
    ):
        parent = Path(row["install_dir"]).parent
        if parent.name:
            _add_root(parent)

    procs = provider.list_processes()
    suggestions = suggest_running_games(conn, procs, search_roots=roots)
    return {
        "suggestions": [
            {
                "pid": s.pid,
                "process_name": s.process_name,
                "exe_path": s.exe_path,
                "suggested_title": s.suggested_title,
                "title_source": s.title_source,
                "install_dir": s.install_dir,
            }
            for s in suggestions
        ]
    }


def _int_param(query: dict[str, list[str]], name: str, default: int, lo: int, hi: int) -> int:
    values = query.get(name)
    if not values:
        return default
    raw = values[-1]
    if not raw.isdigit():
        raise ValueError(f"{name} must be a whole number")
    value = int(raw)
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return value


def _optional_int_param(query: dict[str, list[str]], name: str) -> int | None:
    values = query.get(name)
    if not values or not values[-1]:
        return None
    raw = values[-1]
    if not raw.isdigit():
        raise ValueError(f"{name} must be a whole number")
    return int(raw)


def _slug_key(title: str) -> str:
    slug = _SLUG_RE.sub("_", title.strip().lower()).strip("_")
    return slug[:80] or "manual_achievement"


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "AchievementTracker"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # -- method dispatch ----------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        if not self._host_allowed():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "host not allowed"})
            return
        parts = urlsplit(self.path)
        route = parts.path
        if route in STATIC_ROUTES:
            filename, content_type = STATIC_ROUTES[route]
            self._send(HTTPStatus.OK, (UI_DIR / filename).read_bytes(), content_type)
            return
        if route == "/api/v1/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "version": __version__,
                    "build_id": self.server.current_build_id(),
                    "api_version": 1,
                    "mode": "portable" if is_portable() else "installed",
                    "connector_port": self.server.connector_port,
                    "generated_at": to_iso(self.server.clock()),
                },
            )
            return
        if route == "/api/v1/games":
            self._api_read(
                lambda conn, q: build_v1_games(
                    conn,
                    platform=(q.get("platform") or [None])[-1],
                    external_id=(q.get("external_id") or [None])[-1],
                    name=(q.get("name") or [None])[-1],
                    clock=self.server.clock,
                ),
                parts.query,
            )
            return
        if route.startswith("/api/v1/games/") and route.endswith("/achievements"):
            middle = route[len("/api/v1/games/") : -len("/achievements")]
            if middle.isdigit():
                gid = int(middle)
                conn = _read_connection(self.server.db_path)
                try:
                    payload = build_v1_game_achievements(conn, gid, clock=self.server.clock)
                finally:
                    conn.close()
                if payload is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"game {gid} not found"})
                else:
                    self._send_json(HTTPStatus.OK, payload)
                return
        if route == "/api/v1/events":
            self._api_read(
                lambda conn, q: build_v1_events(
                    conn,
                    since=(q.get("since") or [None])[-1],
                    limit=_int_param(q, "limit", 50, 1, 200),
                    clock=self.server.clock,
                ),
                parts.query,
            )
            return
        if route.startswith("/api/achievements/") and route.endswith("/hints"):
            middle = route[len("/api/achievements/") : -len("/hints")]
            if middle.isdigit():
                aid = int(middle)
                q = parse_qs(parts.query, keep_blank_values=True)
                try:
                    max_tier = _int_param(q, "max_tier", 1, 0, 3)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                conn = _read_connection(self.server.db_path)
                try:
                    view = get_achievement_hints(conn, aid, max_tier=max_tier)
                except UnknownAchievementError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except HintError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                finally:
                    conn.close()
                self._send_json(HTTPStatus.OK, view.to_dict())
                return
        if route.startswith("/api/games/") and route.endswith("/runs"):
            middle = route[len("/api/games/") : -len("/runs")]
            if middle.isdigit():
                gid = int(middle)
                self._api_read(
                    lambda conn, _q: {
                        "game_id": gid,
                        "runs": [r.to_dict() for r in list_game_runs(conn, gid)],
                    },
                    parts.query,
                )
                return
        if route == "/api/timeline":
            def _handle_timeline(conn: sqlite3.Connection, q: dict[str, list[str]]) -> dict[str, Any]:
                lim = _int_param(q, "limit", 120, 1, 500)
                off = _int_param(q, "offset", 0, 0, 100000)
                grd = (q.get("grade") or ["all"])[0]
                raw_g = (q.get("game_id") or ["all"])[0]
                gid = int(raw_g) if raw_g.isdigit() else None
                return build_timeline(
                    conn,
                    grade=grd,
                    game_id=gid,
                    limit=lim,
                    offset=off,
                    clock=self.server.clock,
                )

            self._api_read(_handle_timeline, parts.query)
            return
        if route == "/api/custom-sounds":
            from .notifications import custom_sound_status

            self._send_json(HTTPStatus.OK, custom_sound_status(self.server.db_path.parent))
            return
        if route in ("/api/custom-sound/unlock", "/api/custom-sound/platinum"):
            from .notifications import custom_sound_path

            slot = route.rsplit("/", 1)[-1]
            spath = custom_sound_path(self.server.db_path.parent, slot)
            if not spath.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no custom sound uploaded"})
                return
            self._send(HTTPStatus.OK, spath.read_bytes(), "audio/wav")
            return
        if route == "/api/collections":
            self._api_read(
                lambda conn, _q: {
                    "collections": [
                        {
                            "id": c.id,
                            "name": c.name,
                            "color": c.color,
                            "game_ids": list(c.game_ids),
                        }
                        for c in list_collections(conn)
                    ]
                },
                parts.query,
            )
            return
        if route == "/api/profile-snapshot":
            self._api_read(
                lambda conn, _q: export_profile_snapshot(
                    conn, data_dir=self.server.db_path.parent, clock=self.server.clock
                ),
                parts.query,
            )
            return
        if route == "/api/friends":
            self._api_read(
                lambda conn, _q: {
                    "friends": [
                        {
                            "id": f.id,
                            "display_name": f.display_name,
                            "exported_at": f.exported_at,
                            "level": f.level,
                            "rank_title": f.rank_title,
                            "total_xp": f.total_xp,
                            "total_unlocked": f.total_unlocked,
                            "platinums": f.platinums,
                            "games_count": f.games_count,
                            "imported_at": f.imported_at,
                        }
                        for f in list_friend_profiles(conn)
                    ]
                },
                parts.query,
            )
            return
        if route.startswith("/api/friends/") and route.endswith("/compare"):
            middle = route[len("/api/friends/") : -len("/compare")]
            if middle.isdigit():
                fid = int(middle)
                self._api_read(
                    lambda conn, _q: compare_with_friend(
                        conn,
                        fid,
                        data_dir=self.server.db_path.parent,
                        clock=self.server.clock,
                    ),
                    parts.query,
                )
                return
        if route == "/api/csrf":
            self._send_json(HTTPStatus.OK, {"csrf_token": self.server.csrf_token})
            return
        if route == "/api/summary":
            build_id = self.server.current_build_id()
            self._api_read(
                lambda conn, q: {
                    **build_summary(
                        conn,
                        self.server.clock,
                        cache_dir=self.server.db_path.parent / "cache" / "icons",
                    ),
                    "build_id": build_id,
                },
                parts.query,
            )
            return
        if route == "/api/sessions":
            self._api_read(
                lambda conn, q: build_sessions(
                    conn,
                    days=_int_param(q, "days", 14, 1, 3650),
                    limit=_int_param(q, "limit", 500, 1, 5000),
                    clock=self.server.clock,
                ),
                parts.query,
            )
            return
        if route == "/api/achievements":
            def _handle_achievements(conn: sqlite3.Connection, q: dict[str, list[str]]) -> dict[str, Any]:
                raw_gid = (q.get("game_id") or [""])[-1].strip()
                global_only = raw_gid == "global"
                gid = None if (not raw_gid or raw_gid in ("all", "global")) else _optional_int_param(q, "game_id")
                raw_limit = (q.get("limit") or [""])[-1].strip()
                limit = _int_param(q, "limit", 60, 1, 500) if raw_limit else None
                offset = _int_param(q, "offset", 0, 0, 100_000)
                status = (q.get("status") or ["all"])[-1].strip().lower()
                if status not in ("all", "unlocked", "locked"):
                    raise ValueError("status must be all, unlocked, or locked")
                grade_f = (q.get("grade") or ["all"])[-1].strip().lower()
                if grade_f not in ("all", "platinum", "gold", "silver", "bronze"):
                    raise ValueError("grade must be all, platinum, gold, silver, or bronze")
                hidden_f = (q.get("hidden") or ["all"])[-1].strip().lower()
                if hidden_f not in ("all", "hidden", "visible"):
                    raise ValueError("hidden must be all, hidden, or visible")
                sort = (q.get("sort") or ["default"])[-1].strip().lower()
                if sort not in ("default", "recent", "rarity", "common", "grade", "title", "locked"):
                    raise ValueError("sort must be default, recent, rarity, common, grade, title, or locked")
                return build_achievements(
                    conn,
                    game_id=gid,
                    global_only=global_only,
                    source=(q.get("source") or [None])[-1],
                    platform=(q.get("platform") or [None])[-1],
                    status=status,
                    grade=grade_f,
                    hidden=hidden_f,
                    group=(q.get("group") or [None])[-1],
                    search=(q.get("q") or [None])[-1],
                    sort=sort,
                    offset=offset,
                    limit=limit,
                )

            self._api_read(_handle_achievements, parts.query)
            return
        if route == "/api/plugins-status":
            data_dir = self.server.db_path.parent
            enabled_set = load_enabled_plugins(data_dir)
            store = self.server.credential_store
            saved_profiles = _load_account_profiles(data_dir)
            items = []
            for pid, manifest in sorted(BUILTIN_MANIFESTS.items()):
                sec_name = _PLUGIN_SECRETS.get(pid)
                all_secs = _PLUGIN_ALL_SECRETS.get(pid, (sec_name,) if sec_name else ())
                secrets_status = {
                    sn: (resolve_secret(sn, store=store) is not None)
                    for sn in all_secs
                    if sn
                }
                sec_ok = bool(secrets_status) and all(secrets_status.values())
                acct_label = saved_profiles.get(pid)
                if not acct_label and sec_ok:
                    acct_label = _resolve_account_label(
                        pid, data_dir, store, allow_network=False
                    )
                items.append(
                    {
                        "id": pid,
                        "name": manifest.name,
                        "enabled": pid in enabled_set,
                        "permissions": list(manifest.permissions),
                        "secret_name": sec_name,
                        "secret_env": KNOWN_SECRETS.get(sec_name) if sec_name else None,
                        "secret_configured": sec_ok,
                        "secrets_status": secrets_status,
                        "account_label": acct_label if sec_ok else None,
                    }
                )
            self._send_json(HTTPStatus.OK, {"plugins": items})
            return
        if route == "/api/psn-lookup-config":
            handles = load_psn_lookup_handles(self.server.db_path.parent)
            self._send_json(HTTPStatus.OK, {"lookup_handles": handles})
            return
        if route == "/api/valorant-status":
            data_dir = self.server.db_path.parent
            vstate = load_valorant_state(data_dir)
            enabled = "valorant" in load_enabled_plugins(data_dir)
            secret_ok = resolve_secret("valorant_api_key") is not None
            self._send_json(
                HTTPStatus.OK,
                {
                    "name": vstate["name"],
                    "tag": vstate["tag"],
                    "region": vstate["region"],
                    "stats": vstate["stats"],
                    "last_synced_at": vstate["last_synced_at"],
                    "enabled": enabled,
                    "secret_configured": secret_ok,
                },
            )
            return
        if route in ("/api/hoyolab-zzz-status", "/api/hoyolab-status"):
            data_dir = self.server.db_path.parent
            hstate = load_hoyolab_zzz_state(data_dir)
            hall = load_hoyolab_all_state(data_dir)
            enabled = "hoyolab" in load_enabled_plugins(data_dir)
            secret_ok = bool(resolve_secret("hoyolab_ltuid") and resolve_secret("hoyolab_ltoken"))
            self._send_json(
                HTTPStatus.OK,
                {
                    **hstate,
                    "games": hall,
                    "enabled": enabled,
                    "secret_configured": secret_ok,
                },
            )
            return
        if route == "/api/settings":
            self._send_json(HTTPStatus.OK, load_user_settings(self.server.db_path.parent).to_dict())
            return
        if route == "/api/screen-watcher":
            data_dir = self.server.db_path.parent
            us = load_user_settings(data_dir)
            rules = [r.to_dict() for r in list_all_visual_rules(data_dir)]
            self._send_json(
                HTTPStatus.OK,
                {
                    "enabled": bool(us.screen_watcher_enabled),
                    "supported": sys.platform == "win32",
                    "rules": rules,
                },
            )
            return
        if route == "/api/startup-status":
            supported = sys.platform == "win32"
            cmd = None
            if supported:
                try:
                    cmd = get_windows_startup()
                except TrayError:
                    cmd = None
            self._send_json(
                HTTPStatus.OK,
                {
                    "supported": supported,
                    "enabled": bool(cmd),
                    "command": cmd,
                    "restart_supported": self.server.on_restart_requested is not None,
                },
            )
            return
        if route == "/api/watchers":
            data_dir = self.server.db_path.parent
            try:
                cfg = load_watcher_config(data_dir)
            except WatcherConfigError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            fw_items = []
            for fw in cfg.file_watchers:
                try:
                    exists = fw.file_path.is_file()
                except OSError:
                    exists = False
                fw_items.append(
                    {
                        "id": fw.id,
                        "game": fw.game,
                        "file_path": str(fw.file_path),
                        "format": fw.format,
                        "exists": exists,
                    }
                )
            self._send_json(
                HTTPStatus.OK,
                {
                    "file_watchers": fw_items,
                    "shadps4_dirs": [str(p) for p in cfg.shadps4_dirs],
                    "rpcs3_dirs": [str(p) for p in cfg.rpcs3_dirs],
                    "appid_dirs": [str(p) for p in cfg.appid_dirs],
                    "scan_install_dirs": bool(cfg.scan_install_dirs),
                },
            )
            return
        if route == "/api/hints/export":
            def _handle_export_hints(conn: sqlite3.Connection, q: dict[str, list[str]]) -> dict[str, Any]:
                gid = _optional_int_param(q, "game_id")
                if gid is None or gid <= 0:
                    raise ValueError("game_id must be a positive integer")
                return export_hint_pack(conn, gid)

            self._api_read(_handle_export_hints, parts.query)
            return
        if route == "/api/running-suggestions":
            self._api_read(
                lambda conn, q: build_running_suggestions(
                    conn,
                    self.server.provider_factory(),
                    extra_folders=q.get("folder", []),
                ),
                parts.query,
            )
            return
        if route.startswith("/api/icons/"):
            rel = route[len("/api/icons/") :]
            if not is_safe_cached_relpath(rel):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            icon_file = (self.server.db_path.parent / "cache" / "icons" / rel).resolve()
            cache_root = (self.server.db_path.parent / "cache" / "icons").resolve()
            if cache_root not in icon_file.parents or not icon_file.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            mime = MIME_BY_EXT.get(icon_file.suffix.lower())
            if not mime:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            self._send(
                HTTPStatus.OK,
                icon_file.read_bytes(),
                mime,
                extra={"Cache-Control": "private, max-age=86400"},
            )
            return
        if route in ACTION_ROUTES:
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"error": "use POST with X-CSRF-Token"},
                extra={"Allow": "POST"},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "host not allowed"})
            return
        route = urlsplit(self.path).path
        if route not in ACTION_ROUTES:
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read-only"}, extra={"Allow": "GET"}
            )
            return
        if not self._origin_allowed():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross-origin request rejected"})
            return
        if not self._csrf_valid():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "missing or invalid CSRF token"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Content-Type must be application/json"}
            )
            return
        if route == "/api/actions/import-hints":
            max_bytes = MAX_HINT_IMPORT_BODY_BYTES
        elif route in (
            "/api/actions/set-game-icon",
            "/api/actions/import-friend",
            "/api/actions/set-custom-sound",
        ):
            max_bytes = MAX_ICON_UPLOAD_BODY_BYTES
        else:
            max_bytes = MAX_ACTION_BODY_BYTES
        body = self._read_json_body(max_bytes=max_bytes)
        if body is None:
            return
        self._dispatch_action(route, body)

    def _method_not_allowed(self) -> None:
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read-only"}, extra={"Allow": "GET"})

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = _method_not_allowed

    # -- action handlers ----------------------------------------------------

    def _dispatch_action(self, route: str, body: dict[str, Any]) -> None:
        try:
            if route == "/api/actions/backup":
                stamp = self.server.clock().strftime("%Y%m%d-%H%M%S")
                dest = self.server.db_path.parent / "backups" / f"tracker-{stamp}.db"
                res = backup_database(self.server.db_path, dest)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "filename": res.destination.name,
                        "size_bytes": res.size_bytes,
                        "schema_version": res.schema_version,
                    },
                )
                return

            if route == "/api/actions/undo-last-merge":
                snap = self.server.db_path.parent / "backups" / "pre-merge-latest.db"
                if not snap.is_file():
                    raise ValueError("No recent merge backup available to undo.")
                res = restore_database(
                    snap,
                    self.server.db_path,
                    safety_backup=False,
                    clock=self.server.clock,
                )
                try:
                    snap.unlink(missing_ok=True)
                except OSError:
                    pass
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "restored_from": snap.name,
                        "schema_version": res.schema_version,
                    },
                )
                return

            if route == "/api/actions/import-old-data":
                src_folder = _body_str(body, "source_folder")
                res = import_portable_data(src_folder, self.server.db_path.parent)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "source_data_dir": str(res.source_data_dir),
                        "schema_version": res.schema_version,
                        "configs_copied": res.configs_copied,
                        "icons_copied": res.icons_copied,
                    },
                )
                return

            if route == "/api/actions/preview-sound":
                grade = _body_opt_str(body, "grade") or "gold"
                cur_s = load_user_settings(self.server.db_path.parent)
                pack = _body_opt_str(body, "sound_pack") or cur_s.sound_pack
                raw_vol = body.get("sound_volume")
                if raw_vol is None:
                    vol = cur_s.sound_volume
                elif isinstance(raw_vol, bool) or not isinstance(raw_vol, (int, float)):
                    raise ValueError("sound_volume must be a number between 0 and 100")
                else:
                    vol = max(0, min(100, int(round(float(raw_vol)))))
                from .notifications import play_trophy_chime

                played = play_trophy_chime(
                    grade,
                    sound_enabled=True,
                    sound_pack=pack,
                    sound_volume=vol,
                    data_dir=self.server.db_path.parent,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "played": played, "sound_pack": pack, "sound_volume": vol},
                )
                return

            if route == "/api/actions/set-custom-sound":
                from .notifications import clear_custom_sound, custom_sound_status, save_custom_sound

                slot = _body_str(body, "slot").lower()
                data_dir = self.server.db_path.parent
                if bool(body.get("clear")):
                    clear_custom_sound(data_dir, slot)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "slot": slot, "status": custom_sound_status(data_dir)},
                    )
                    return
                b64_raw = _body_str(body, "data_base64")
                if "," in b64_raw and b64_raw.lower().startswith("data:"):
                    b64_raw = b64_raw.split(",", 1)[1]
                try:
                    wav_bytes = base64.b64decode(b64_raw, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ValueError("invalid base64 WAV payload") from exc
                save_custom_sound(data_dir, slot, wav_bytes)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "slot": slot, "status": custom_sound_status(data_dir)},
                )
                return

            conn = open_database(self.server.db_path)
            try:
                if route == "/api/actions/add-game":
                    name = _body_str(body, "name")
                    proc = _body_opt_str(body, "process_name")
                    exe = _body_opt_str(body, "exe_path")
                    idir = _body_opt_str(body, "install_dir")
                    alias = _body_opt_str(body, "alias")
                    with_exclusions = bool(body.get("with_helper_exclusions", False))
                    if not (proc or exe or idir):
                        raise ValueError("provide process_name, exe_path, or install_dir")
                    with transaction(conn):
                        gid = add_game(conn, name, clock=self.server.clock)
                        add_executable(
                            conn, gid, process_name=proc, exe_path=exe, install_dir=idir, clock=self.server.clock
                        )
                        if idir and with_exclusions:
                            for helper in DEFAULT_FOLDER_EXCLUDED_PROCESSES:
                                add_executable(
                                    conn, gid, process_name=helper, excluded=True, clock=self.server.clock
                                )
                        if alias:
                            add_alias(conn, gid, alias)
                        if idir:
                            local_aid = _read_local_steam_appid(Path(idir))
                            if local_aid:
                                try:
                                    set_external_id(conn, gid, "steam", local_aid, clock=self.server.clock)
                                except RegistryError:
                                    pass
                    enrich = auto_enrich_game_catalogs(
                        conn,
                        [gid],
                        data_dir=self.server.db_path.parent,
                        api_key=resolve_secret("steam_api_key"),
                        delay=0.0,
                        clock=self.server.clock,
                    )
                    self._send_json(
                        HTTPStatus.CREATED,
                        {
                            "ok": True,
                            "game_id": gid,
                            "name": name,
                            "definitions_imported": enrich.definitions_imported,
                        },
                    )
                    return

                if route == "/api/actions/rename-game":
                    gid = _body_int(body, "game_id")
                    new_name = _body_str(body, "new_name")
                    rename_game(conn, gid, new_name)
                    self._send_json(HTTPStatus.OK, {"ok": True, "game_id": gid, "name": new_name})
                    return

                if route == "/api/actions/manual-achievement":
                    raw_gid = body.get("game_id")
                    if raw_gid is None or raw_gid == "":
                        gid = None
                    elif isinstance(raw_gid, bool) or not isinstance(raw_gid, int):
                        raise ValueError("game_id must be an integer or null")
                    else:
                        gid = raw_gid
                    title = _body_str(body, "title")
                    key = _body_opt_str(body, "key") or _slug_key(title)
                    desc = _body_opt_str(body, "description")
                    record, created = record_manual_achievement(
                        conn, game_id=gid, key=key, title=title, description=desc, clock=self.server.clock
                    )
                    self._send_json(
                        HTTPStatus.CREATED if created else HTTPStatus.OK,
                        {
                            "ok": True,
                            "created": created,
                            "achievement_id": record.achievement_id,
                            "key": record.key,
                            "title": record.title,
                            "source": record.source,
                            "verification_level": record.verification_level,
                        },
                    )
                    return

                if route == "/api/actions/evaluate":
                    newly = evaluate_database(conn, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "unlocked_count": len(newly),
                            "unlocked": [
                                {"game_name": u.game_name, "key": u.key, "title": u.title}
                                for u in newly
                            ],
                        },
                    )
                    return

                if route == "/api/actions/scan-library":
                    do_steam = bool(body.get("steam", False))
                    do_epic = bool(body.get("epic", False))
                    do_xbox = bool(body.get("xbox", False))
                    do_ubisoft = bool(body.get("ubisoft", False))
                    do_battlenet = bool(body.get("battlenet", False))
                    do_gog = bool(body.get("gog", False))
                    do_riot = bool(body.get("riot", False))
                    folder_raw = _body_opt_str(body, "folder")
                    do_add = bool(body.get("add", False))
                    by_folder = bool(body.get("by_folder", True))
                    if not (
                        do_steam
                        or do_epic
                        or do_xbox
                        or do_ubisoft
                        or do_battlenet
                        or do_gog
                        or do_riot
                        or folder_raw
                    ):
                        raise ValueError("select at least one launcher or provide a games folder")

                    discovered = []
                    skipped_count = 0
                    any_launcher = (
                        do_steam
                        or do_epic
                        or do_xbox
                        or do_ubisoft
                        or do_battlenet
                        or do_gog
                        or do_riot
                    )
                    do_common = bool(body.get("common_folders", any_launcher))
                    scanners: list[tuple[bool, Callable[[], Any]]] = [
                        (do_steam, scan_steam),
                        (do_epic, scan_epic),
                        (do_xbox, scan_xbox),
                        (do_ubisoft, scan_ubisoft),
                        (do_battlenet, scan_battlenet),
                        (do_gog, scan_gog),
                        (do_riot, scan_riot),
                        (do_common, scan_common_game_folders),
                    ]
                    for enabled_sc, fn in scanners:
                        if not enabled_sc:
                            continue
                        try:
                            r = fn()
                            discovered.extend(r.games)
                            skipped_count += len(r.skipped)
                        except OSError:
                            continue
                    data_dir = self.server.db_path.parent
                    cur_settings = load_user_settings(data_dir)
                    saved_folders = list(cur_settings.game_folders)
                    if folder_raw:
                        folder_path = Path(folder_raw)
                        if not folder_path.is_dir():
                            raise ValueError(f"folder not found: {folder_raw}")
                        norm_new = str(folder_path.resolve())
                        if norm_new.casefold() not in {p.casefold() for p in saved_folders}:
                            saved_folders.append(norm_new)
                            save_user_settings(data_dir, {"game_folders": saved_folders})

                    seen_folder_scans: set[str] = set()
                    for sf in saved_folders:
                        try:
                            fp = Path(sf)
                            if not fp.is_dir():
                                continue
                            fk = str(fp.resolve()).casefold()
                            if fk in seen_folder_scans:
                                continue
                            seen_folder_scans.add(fk)
                            r = scan_folder(fp)
                            discovered.extend(r.games)
                            skipped_count += len(r.skipped)
                        except OSError:
                            continue

                    added_count = 0
                    already_count = 0
                    definitions_imported = 0
                    matched_appids = 0
                    added_games: list[dict[str, Any]] = []
                    if do_add and discovered:
                        launcher_by_title = {
                            g.title.casefold(): g.launcher for g in discovered if g.title
                        }
                        reg = register_discovered(
                            conn, discovered, by_folder=by_folder, clock=self.server.clock
                        )
                        added_count = len(reg.added)
                        already_count = len(reg.already_registered)
                        skipped_count += len(reg.skipped)
                        added_games = [
                            {
                                "game_id": gid,
                                "name": title,
                                "launcher": launcher_by_title.get(title.casefold()),
                            }
                            for gid, title in reg.added
                        ]
                        if reg.added:
                            enrich = auto_enrich_game_catalogs(
                                conn,
                                [gid for gid, _title in reg.added],
                                data_dir=self.server.db_path.parent,
                                api_key=resolve_secret("steam_api_key"),
                                clock=self.server.clock,
                            )
                            definitions_imported = enrich.definitions_imported
                            matched_appids = enrich.matched_appids

                    duplicates_merged = 0
                    if do_add:
                        am = auto_merge_duplicate_games(conn, clock=self.server.clock)
                        duplicates_merged = am.games_removed

                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "found": len(discovered),
                            "added": added_count,
                            "added_games": added_games,
                            "already_registered": already_count,
                            "skipped": skipped_count,
                            "matched_appids": matched_appids,
                            "definitions_imported": definitions_imported,
                            "duplicates_merged": duplicates_merged,
                            "sample": [
                                {"title": g.title, "launcher": g.launcher}
                                for g in discovered[:20]
                            ],
                        },
                    )
                    return

                if route == "/api/actions/match-steam-catalog":
                    raw_gid = body.get("game_id")
                    raw_steam_id = _body_opt_str(body, "steam_app_id")
                    raw_search_title = _body_opt_str(body, "search_title")
                    raw_limit = body.get("limit")
                    if raw_limit is not None:
                        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not (1 <= raw_limit <= 5000):
                            raise ValueError("limit must be an integer between 1 and 5000")
                    cache_icons = bool(body.get("cache_icons", False))

                    if raw_gid is not None and not isinstance(raw_gid, bool):
                        if not isinstance(raw_gid, int) or raw_gid <= 0:
                            raise ValueError("game_id must be a positive integer")
                        grow = conn.execute("SELECT id, name FROM games WHERE id = ?", (raw_gid,)).fetchone()
                        if grow is None:
                            raise UnknownGameError(f"no game with id {raw_gid}")
                        if raw_steam_id:
                            if not raw_steam_id.isdigit():
                                raise ValueError("steam_app_id must be numeric")
                            set_game_auto_match(conn, raw_gid, disabled=False)
                            set_external_id(conn, raw_gid, "steam", raw_steam_id, clock=self.server.clock)
                        elif raw_search_title:
                            hit = search_steam_app_by_title(
                                raw_search_title, data_dir=self.server.db_path.parent
                            )
                            if hit is not None:
                                set_game_auto_match(conn, raw_gid, disabled=False)
                                set_external_id(conn, raw_gid, "steam", hit.app_id, clock=self.server.clock)
                                if raw_search_title.casefold() != str(grow["name"]).casefold():
                                    try:
                                        add_alias(conn, raw_gid, raw_search_title)
                                    except RegistryError:
                                        pass
                        target_ids = [raw_gid]
                    else:
                        game_rows = conn.execute(
                            "SELECT id FROM games WHERE category = 'game' AND disable_auto_match = 0 ORDER BY name COLLATE NOCASE"
                        ).fetchall()
                        # Target all real games without Steam achievement definitions yet.
                        have_steam_defs = {
                            int(r[0])
                            for r in conn.execute(
                                "SELECT DISTINCT game_id FROM achievements "
                                "WHERE game_id IS NOT NULL AND source = 'platform_import' "
                                "AND lower(coalesce(platform, '')) = 'steam'"
                            )
                        }
                        target_ids = [int(r["id"]) for r in game_rows if int(r["id"]) not in have_steam_defs]
                        if raw_limit is not None:
                            target_ids = target_ids[:raw_limit]

                    enrich = auto_enrich_game_catalogs(
                        conn,
                        target_ids,
                        data_dir=self.server.db_path.parent,
                        api_key=resolve_secret("steam_api_key"),
                        clock=self.server.clock,
                    )
                    icons_dl = 0
                    if cache_icons and enrich.definitions_imported > 0:
                        try:
                            ic = cache_icons_for_database(
                                conn,
                                cache_dir=self.server.db_path.parent / "cache" / "icons",
                                game_id=raw_gid if isinstance(raw_gid, int) else None,
                                platform="steam",
                                limit=None,
                            )
                            icons_dl = ic.downloaded
                        except (OSError, AdapterError):
                            pass
                    steam_online_enabled = "steam" in load_enabled_plugins(self.server.db_path.parent)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "checked": enrich.checked,
                            "matched_appids": enrich.matched_appids,
                            "schemas_synced": enrich.schemas_synced,
                            "definitions_imported": enrich.definitions_imported,
                            "unmatched": enrich.unmatched,
                            "icons_downloaded": icons_dl,
                            "steam_online_enabled": steam_online_enabled,
                        },
                    )
                    return

                if route == "/api/actions/fetch-psn-catalog":
                    raw_gid = _body_int(body, "game_id")
                    np_comm_id = _body_opt_str(body, "np_communication_id")
                    svc_opt = _body_opt_str(body, "np_service_name")
                    cache_icons = bool(body.get("cache_icons", True))
                    grow = conn.execute("SELECT id, name FROM games WHERE id = ?", (raw_gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {raw_gid}")
                    if np_comm_id:
                        set_game_auto_match(conn, raw_gid, disabled=False)
                    npsso = resolve_secret("psn_npsso", store=self.server.credential_store) or ""
                    if not npsso:
                        raise AdapterError(
                            "PlayStation account not connected yet — click Sign in with PlayStation under Manage & Sync first."
                        )
                    np_id, svc, defs_seen = auto_sync_psn_catalog_for_game(
                        conn,
                        game_id=raw_gid,
                        game_name=str(grow["name"]),
                        npsso=npsso,
                        data_dir=self.server.db_path.parent,
                        np_communication_id=np_comm_id,
                        np_service_name=svc_opt,
                        clock=self.server.clock,
                    )
                    if defs_seen > 0:
                        sync_derived_platinums(conn, clock=self.server.clock)
                    icons_dl = 0
                    if cache_icons and defs_seen > 0:
                        ic = cache_icons_for_database(
                            conn,
                            cache_dir=self.server.db_path.parent / "cache" / "icons",
                            game_id=raw_gid,
                            platform="psn",
                            limit=200,
                        )
                        icons_dl = ic.downloaded
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "matched": np_id is not None,
                            "np_communication_id": np_id,
                            "np_service_name": svc,
                            "definitions_imported": defs_seen,
                            "icons_downloaded": icons_dl,
                        },
                    )
                    return

                if route == "/api/actions/set-psn-lookup-handles":
                    raw_handles = body.get("handles")
                    if isinstance(raw_handles, str):
                        parsed_handles = [x.strip() for x in raw_handles.replace("\n", ",").split(",") if x.strip()]
                    elif isinstance(raw_handles, list) and all(isinstance(x, str) for x in raw_handles):
                        parsed_handles = [x.strip() for x in raw_handles if x.strip()]
                    else:
                        raise ValueError("handles must be a list of PSN Online IDs or a comma-separated string")
                    saved = save_psn_lookup_handles(self.server.db_path.parent, parsed_handles)
                    self._send_json(HTTPStatus.OK, {"ok": True, "lookup_handles": saved})
                    return

                if route == "/api/actions/match-psn-catalog":
                    played_only = bool(body.get("played_only", True))
                    cache_icons = bool(body.get("cache_icons", True))
                    raw_limit = body.get("limit")
                    lim = None
                    if raw_limit is not None:
                        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not (1 <= raw_limit <= 500):
                            raise ValueError("limit must be an integer between 1 and 500")
                        lim = raw_limit
                    else:
                        lim = 15
                    npsso = resolve_secret("psn_npsso", store=self.server.credential_store) or ""
                    if not npsso:
                        raise AdapterError(
                            "PlayStation account not connected yet — click Sign in with PlayStation under Manage & Sync first."
                        )
                    res = auto_match_psn_catalogs(
                        conn,
                        npsso=npsso,
                        data_dir=self.server.db_path.parent,
                        played_only=played_only,
                        limit=lim,
                        clock=self.server.clock,
                    )
                    if res.definitions_imported > 0:
                        sync_derived_platinums(conn, clock=self.server.clock)
                    icons_dl = 0
                    if cache_icons and res.definitions_imported > 0:
                        ic = cache_icons_for_database(
                            conn,
                            cache_dir=self.server.db_path.parent / "cache" / "icons",
                            platform="psn",
                            limit=200,
                        )
                        icons_dl = ic.downloaded
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "checked": res.checked,
                            "matched": res.matched,
                            "definitions_imported": res.definitions_imported,
                            "unmatched": res.unmatched,
                            "icons_downloaded": icons_dl,
                        },
                    )
                    return

                if route == "/api/actions/set-game-icon":
                    raw_gid = _body_int(body, "game_id")
                    grow = conn.execute("SELECT id FROM games WHERE id = ?", (raw_gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {raw_gid}")
                    if bool(body.get("clear_hero")):
                        clear_game_hero(conn, raw_gid)
                        self._send_json(HTTPStatus.OK, {"ok": True, "hero_icon": None})
                        return
                    if bool(body.get("use_sidebar_icon")):
                        rel = use_sidebar_icon_as_cover(
                            conn,
                            raw_gid,
                            cache_dir=self.server.db_path.parent / "cache" / "icons",
                        )
                        self._send_json(HTTPStatus.OK, {"ok": True, "icon": _local_icon_route(rel)})
                        return
                    b64_raw = _body_str(body, "data_base64")
                    if "," in b64_raw and b64_raw.lower().startswith("data:"):
                        b64_raw = b64_raw.split(",", 1)[1]
                    try:
                        img_bytes = base64.b64decode(b64_raw, validate=True)
                    except (binascii.Error, ValueError) as exc:
                        raise ValueError("invalid base64 image payload") from exc
                    target_slot = (_body_opt_str(body, "target") or "cover").lower()
                    if target_slot == "hero":
                        rel = save_custom_game_hero(
                            conn,
                            raw_gid,
                            img_bytes,
                            cache_dir=self.server.db_path.parent / "cache" / "icons",
                        )
                        self._send_json(HTTPStatus.OK, {"ok": True, "hero_icon": _local_icon_route(rel)})
                        return
                    rel = save_custom_game_icon(
                        conn,
                        raw_gid,
                        img_bytes,
                        cache_dir=self.server.db_path.parent / "cache" / "icons",
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "icon": _local_icon_route(rel)})
                    return

                if route == "/api/actions/test-screen-ocr":
                    res = test_windows_ocr_now()
                    self._send_json(HTTPStatus.OK, res)
                    return
                if route == "/api/actions/add-visual-rule":
                    game = _body_str(body, "game")
                    ach_title = _body_str(body, "achievement_title")
                    ach_key = _body_opt_str(body, "achievement_key") or ach_title
                    raw_phrases = body.get("phrases")
                    if isinstance(raw_phrases, str):
                        phrases = [p.strip() for p in raw_phrases.split(",") if p.strip()]
                    elif isinstance(raw_phrases, list):
                        phrases = [str(p).strip() for p in raw_phrases if str(p).strip()]
                    else:
                        phrases = []
                    raw_ctx = body.get("context_phrases")
                    if isinstance(raw_ctx, str):
                        ctx = [p.strip() for p in raw_ctx.split(",") if p.strip()]
                    elif isinstance(raw_ctx, list):
                        ctx = [str(p).strip() for p in raw_ctx if str(p).strip()]
                    else:
                        ctx = []
                    zone = _body_opt_str(body, "zone") or "any"
                    rule = add_custom_visual_rule(
                        self.server.db_path.parent,
                        game=game,
                        achievement_key=ach_key,
                        achievement_title=ach_title,
                        phrases=phrases,
                        zone=zone,
                        context_phrases=ctx,
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "rule": rule.to_dict()})
                    return
                if route == "/api/actions/remove-visual-rule":
                    rid = _body_str(body, "rule_id")
                    removed = remove_custom_visual_rule(self.server.db_path.parent, rid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "removed": removed, "rule_id": rid})
                    return
                if route == "/api/actions/restart-app":
                    cb = self.server.on_restart_requested
                    if cb is None:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "Background auto-restart is only available when running via the Windows tray launcher."},
                        )
                        return
                    import threading

                    threading.Timer(0.15, cb).start()
                    self._send_json(HTTPStatus.OK, {"ok": True, "restarting": True})
                    return
                if route == "/api/actions/set-startup":
                    if not isinstance(body.get("enabled"), bool):
                        raise ValueError("enabled must be a boolean")
                    enabled_val = bool(body["enabled"])
                    cmd = set_windows_startup(enabled_val)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "enabled": bool(cmd) if enabled_val else False, "command": cmd},
                    )
                    return

                if route == "/api/actions/import-steam-local":
                    names_by_id = {g.id: g.name for g in list_games(conn)}
                    targets = [
                        (link.game_id, names_by_id[link.game_id], link.external_id)
                        for link in list_external_ids(conn)
                        if link.platform == "steam" and link.game_id in names_by_id
                    ]
                    synced = missing = defs = newly = already = 0
                    for gid, _gname, aid in targets:
                        items = read_local_steam_achievements(aid)
                        if not items:
                            missing += 1
                            continue
                        set_external_id(conn, gid, "steam", aid, clock=self.server.clock)
                        res = record_imported_achievements(
                            conn,
                            game_id=gid,
                            items=items,
                            source="platform_import",
                            origin="platform_import",
                            verification_level="platform_verified",
                            adapter_id="steam",
                            clock=self.server.clock,
                        )
                        synced += 1
                        defs += res.definitions_seen
                        newly += res.newly_unlocked
                        already += res.already_unlocked
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "synced_games": synced,
                            "missing_cache": missing,
                            "definitions": defs,
                            "newly_unlocked": newly,
                            "already_unlocked": already,
                        },
                    )
                    return

                if route == "/api/actions/sync-icons":
                    raw_limit = body.get("limit")
                    if raw_limit is not None:
                        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not 1 <= raw_limit <= 10000:
                            raise ValueError("limit must be an integer between 1 and 10000")
                    res = cache_icons_for_database(
                        conn,
                        cache_dir=self.server.db_path.parent / "cache" / "icons",
                        limit=raw_limit,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "downloaded": res.downloaded,
                            "already_cached": res.already_cached,
                            "failed": res.failed,
                            "sample_error": res.sample_error,
                        },
                    )
                    return

                if route == "/api/actions/sync-game-icons":
                    offline_only = bool(body.get("offline", False))
                    if not offline_only:
                        npsso = resolve_secret("psn_npsso") or ""
                        if npsso:
                            try:
                                refresh_psn_game_icon_urls(
                                    conn, npsso=npsso, data_dir=self.server.db_path.parent
                                )
                            except (AdapterError, PluginDisabledError):
                                pass
                    res = sync_game_icons(
                        conn,
                        cache_dir=self.server.db_path.parent / "cache" / "icons",
                        download_remote=not offline_only,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "extracted_exe": res.extracted_exe,
                            "from_steam_cache": res.from_steam_cache,
                            "downloaded": res.downloaded,
                            "from_trophy_fallback": res.from_trophy_fallback,
                            "already_set": res.already_set,
                            "failed": res.failed,
                        },
                    )
                    return

                if route == "/api/actions/toggle-plugin":
                    pid = _body_str(body, "plugin_id").lower()
                    if pid not in BUILTIN_MANIFESTS:
                        raise ValueError(f"unknown plugin {pid!r}")
                    enabled = bool(body.get("enabled"))
                    set_plugin_enabled(self.server.db_path.parent, pid, enabled)
                    self._send_json(HTTPStatus.OK, {"ok": True, "plugin_id": pid, "enabled": enabled})
                    return

                if route == "/api/actions/merge-games":
                    src_id = _body_int(body, "source_id")
                    dst_id = _body_int(body, "target_id")
                    can_undo = False
                    try:
                        snap = self.server.db_path.parent / "backups" / "pre-merge-latest.db"
                        backup_database(self.server.db_path, snap)
                        can_undo = True
                    except (BackupError, OSError):
                        pass
                    res = merge_games(conn, src_id, dst_id)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "source_id": res.source_id,
                            "source_name": res.source_name,
                            "target_id": res.target_id,
                            "target_name": res.target_name,
                            "sessions_moved": res.sessions_moved,
                            "achievements_moved": res.achievements_moved,
                            "achievements_deduped": res.achievements_deduped,
                            "can_undo": can_undo,
                        },
                    )
                    return
                if route == "/api/actions/auto-merge-duplicates":
                    pending_groups = find_auto_merge_groups(conn)
                    can_undo = False
                    if pending_groups:
                        try:
                            snap = self.server.db_path.parent / "backups" / "pre-merge-latest.db"
                            backup_database(self.server.db_path, snap)
                            can_undo = True
                        except (BackupError, OSError):
                            pass
                    am = auto_merge_duplicate_games(conn, clock=self.server.clock)
                    if am.games_removed > 0:
                        sync_derived_platinums(conn, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "groups_merged": am.groups_merged,
                            "games_removed": am.games_removed,
                            "merged_pairs": [
                                {"source": s, "target": t} for s, t in am.merged_pairs
                            ],
                            "can_undo": can_undo and am.games_removed > 0,
                        },
                    )
                    return
                if route == "/api/actions/sync-rarity":
                    raw_limit = body.get("limit")
                    lim = None
                    if raw_limit is not None:
                        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not (1 <= raw_limit <= 500):
                            raise ValueError("limit must be an integer between 1 and 500")
                        lim = raw_limit
                    games_upd = 0
                    rows_upd = 0
                    ran_any = False
                    last_disabled: PluginDisabledError | None = None
                    try:
                        sg, sr = sync_steam_rarity_for_database(
                            conn, data_dir=self.server.db_path.parent, limit=lim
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
                                conn, npsso=npsso, data_dir=self.server.db_path.parent, limit=lim
                            )
                            games_upd += pg
                            rows_upd += pr
                            ran_any = True
                        except PluginDisabledError as exc:
                            last_disabled = exc
                    if not ran_any and last_disabled is not None:
                        raise last_disabled
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "games_updated": games_upd,
                            "achievements_updated": rows_upd,
                        },
                    )
                    return
                if route == "/api/actions/sync-metadata":
                    only_missing = bool(body.get("only_missing", True))
                    games_upd = 0
                    rows_upd = 0
                    ran_any = False
                    last_disabled_m: PluginDisabledError | None = None
                    try:
                        sg, sr = sync_steam_descriptions_and_hidden(
                            conn,
                            data_dir=self.server.db_path.parent,
                            api_key=resolve_secret("steam_api_key"),
                            only_missing=only_missing,
                        )
                        games_upd += sg
                        rows_upd += sr
                        ran_any = True
                    except PluginDisabledError as exc:
                        last_disabled_m = exc
                    npsso = resolve_secret("psn_npsso") or ""
                    if npsso:
                        try:
                            pg, pr = sync_psn_hidden_and_descriptions(
                                conn,
                                npsso=npsso,
                                data_dir=self.server.db_path.parent,
                                only_missing=only_missing,
                            )
                            games_upd += pg
                            rows_upd += pr
                            _gg, gr = sync_psn_trophy_groups_for_database(
                                conn,
                                npsso=npsso,
                                data_dir=self.server.db_path.parent,
                                only_missing=only_missing,
                            )
                            rows_upd += gr
                            ran_any = True
                        except PluginDisabledError as exc:
                            last_disabled_m = exc
                    if not ran_any and last_disabled_m is not None:
                        raise last_disabled_m
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "games_updated": games_upd,
                            "achievements_updated": rows_upd,
                        },
                    )
                    return
                if route == "/api/actions/import-gog-local":
                    raw_gog_db = _body_opt_str(body, "gog_db")
                    name_filter = _body_opt_str(body, "filter") or ""
                    gs = sync_gog_local_achievements(
                        conn,
                        gog_db_path=Path(raw_gog_db) if raw_gog_db else None,
                        name_filter=name_filter,
                        clock=self.server.clock,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "games_synced": gs.games_synced,
                            "games_created": gs.games_created,
                            "definitions_seen": gs.definitions_seen,
                            "newly_unlocked": gs.newly_unlocked,
                            "already_unlocked": gs.already_unlocked,
                        },
                    )
                    return
                if route == "/api/actions/sync-valorant":
                    raw_name = _body_opt_str(body, "name")
                    raw_tag = _body_opt_str(body, "tag")
                    raw_reg = _body_opt_str(body, "region")
                    raw_size = body.get("size", 10)
                    if isinstance(raw_size, bool) or not isinstance(raw_size, int) or not (1 <= raw_size <= 20):
                        raise ValueError("size must be an integer between 1 and 20")
                    api_key = resolve_secret("valorant_api_key") or ""
                    vs = sync_valorant_matches(
                        conn,
                        api_key=api_key,
                        data_dir=self.server.db_path.parent,
                        name=raw_name,
                        tag=raw_tag,
                        region=raw_reg,
                        size=raw_size,
                        clock=self.server.clock,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": vs.game_id,
                            "riot_id": vs.riot_id,
                            "region": vs.region,
                            "matches_fetched": vs.matches_fetched,
                            "new_matches_processed": vs.new_matches_processed,
                            "newly_unlocked": vs.newly_unlocked,
                            "already_unlocked": vs.already_unlocked,
                            "unlocked_titles": list(vs.unlocked_titles),
                            "stats": vs.stats,
                        },
                    )
                    return
                if route == "/api/actions/save-account-secret":
                    plugin_id = _body_str(body, "plugin_id").lower()
                    if plugin_id not in BUILTIN_MANIFESTS:
                        raise ValueError(f"unknown account plugin: {plugin_id!r}")
                    allowed_secs = set(_PLUGIN_ALL_SECRETS.get(plugin_id, ()))
                    raw_secrets = body.get("secrets")
                    if not isinstance(raw_secrets, dict) or not raw_secrets:
                        raise ValueError("enter a key or token before saving")
                    store = (
                        self.server.credential_store
                        if self.server.credential_store is not None
                        else default_credential_store()
                    )
                    saved_names: list[str] = []
                    for sname, sval in raw_secrets.items():
                        clean_name = str(sname).strip()
                        if clean_name not in KNOWN_SECRETS or clean_name not in allowed_secs:
                            raise ValueError(f"unsupported credential {clean_name!r} for {plugin_id}")
                        if not isinstance(sval, str) or not sval.strip():
                            continue
                        try:
                            store.set(clean_name, sval.strip())
                        except CredentialError as exc:
                            raise ValueError(str(exc)) from exc
                        saved_names.append(clean_name)
                    if not saved_names:
                        raise ValueError("enter a non-empty key or token to save")
                    enable_flag = bool(body.get("enable_plugin", True))
                    enabled_now = plugin_id in load_enabled_plugins(self.server.db_path.parent)
                    if enable_flag:
                        set_plugin_enabled(self.server.db_path.parent, plugin_id, True)
                        enabled_now = True
                    all_ok = all(
                        resolve_secret(sn, store=store) is not None
                        for sn in _PLUGIN_ALL_SECRETS.get(plugin_id, ())
                    )
                    acct_label: str | None = None
                    if all_ok:
                        acct_label = _resolve_account_label(
                            plugin_id,
                            self.server.db_path.parent,
                            store,
                            captured_label=_body_opt_str(body, "account_label"),
                            allow_network=True,
                        )
                        if acct_label:
                            _save_account_profile(self.server.db_path.parent, plugin_id, acct_label)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "plugin_id": plugin_id,
                            "saved": saved_names,
                            "enabled": enabled_now,
                            "secret_configured": all_ok,
                            "account_label": acct_label,
                        },
                    )
                    return
                if route == "/api/actions/delete-account-secret":
                    plugin_id = _body_str(body, "plugin_id").lower()
                    if plugin_id not in BUILTIN_MANIFESTS:
                        raise ValueError(f"unknown account plugin: {plugin_id!r}")
                    store = (
                        self.server.credential_store
                        if self.server.credential_store is not None
                        else default_credential_store()
                    )
                    removed_names: list[str] = []
                    for sn in _PLUGIN_ALL_SECRETS.get(plugin_id, ()):
                        try:
                            if store.delete(sn):
                                removed_names.append(sn)
                        except CredentialError:
                            pass
                    if bool(body.get("disable_plugin", True)):
                        set_plugin_enabled(self.server.db_path.parent, plugin_id, False)
                    _save_account_profile(self.server.db_path.parent, plugin_id, None)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "plugin_id": plugin_id,
                            "removed": removed_names,
                            "enabled": False,
                            "secret_configured": False,
                        },
                    )
                    return
                if route == "/api/actions/browser-signin":
                    provider = _body_str(body, "provider").lower()
                    res = interactive_browser_sign_in(provider)
                    if res.cancelled or not res.secrets:
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": True, "provider": provider, "connected": False, "cancelled": True},
                        )
                        return
                    store = (
                        self.server.credential_store
                        if self.server.credential_store is not None
                        else default_credential_store()
                    )
                    saved_names: list[str] = []
                    for sn, sv in res.secrets.items():
                        if sn in KNOWN_SECRETS and sv.strip():
                            store.set(sn, sv.strip())
                            saved_names.append(sn)
                    set_plugin_enabled(self.server.db_path.parent, provider, True)
                    acct_label = _resolve_account_label(
                        provider,
                        self.server.db_path.parent,
                        store,
                        captured_label=res.account_label,
                        allow_network=True,
                    )
                    if acct_label:
                        _save_account_profile(self.server.db_path.parent, provider, acct_label)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "provider": provider,
                            "connected": True,
                            "cancelled": False,
                            "saved": saved_names,
                            "account_label": acct_label,
                        },
                    )
                    return
                if route == "/api/actions/import-psn":
                    data_dir = self.server.db_path.parent
                    npsso = resolve_secret("psn_npsso", store=self.server.credential_store) or ""
                    if not npsso:
                        raise AdapterError("PlayStation token not saved yet — complete Step 2 above first.")
                    summary = sync_psn_account(
                        conn,
                        npsso=npsso,
                        data_dir=data_dir,
                        clock=self.server.clock,
                    )
                    if "PYTEST_CURRENT_TEST" not in os.environ:
                        oid = fetch_psn_my_online_id(npsso)
                        if oid:
                            _save_account_profile(data_dir, "psn", oid)
                    try:
                        sync_psn_playtime(conn, npsso=npsso, data_dir=data_dir, clock=self.server.clock)
                    except (AdapterError, PluginDisabledError):
                        pass
                    icons_dl = 0
                    if bool(body.get("cache_icons", True)):
                        icons_dir = data_dir / "cache" / "icons"
                        ic = cache_icons_for_database(
                            conn, cache_dir=icons_dir, platform="psn", limit=250
                        )
                        icons_dl = ic.downloaded
                        try:
                            sync_game_icons(conn, cache_dir=icons_dir, download_remote=True)
                        except OSError:
                            pass
                    am_psn = auto_merge_duplicate_games(conn, clock=self.server.clock)
                    sync_derived_platinums(conn, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "games_synced": summary.games_synced,
                            "games_created": summary.games_created,
                            "games_linked_existing": summary.games_linked_existing,
                            "trophies_seen": summary.trophies_seen,
                            "newly_unlocked": summary.newly_unlocked,
                            "already_unlocked": summary.already_unlocked,
                            "icons_downloaded": icons_dl,
                            "duplicates_merged": am_psn.games_removed,
                        },
                    )
                    return
                if route == "/api/actions/import-steam":
                    data_dir = self.server.db_path.parent
                    api_key = resolve_secret("steam_api_key", store=self.server.credential_store) or ""
                    if not api_key:
                        raise AdapterError("Steam API key not saved yet — complete Step 2 above first.")
                    steam_id = _body_opt_str(body, "steam_id") or find_local_steam_id()
                    if not steam_id:
                        raise AdapterError(
                            "Could not auto-detect your Steam ID on this PC — enter your 17-digit SteamID64."
                        )
                    # Link any local steam_appid.txt / .ini files before syncing Steam games
                    try:
                        link_local_steam_appids(conn, clock=self.server.clock)
                    except OSError:
                        pass
                    # Also import played owned Steam games (including uninstalled ones) when Steam profile is public
                    games_created = 0
                    owned_games = fetch_owned_steam_games(
                        api_key, steam_id, data_dir=data_dir
                    )
                    owned_appids: set[str] | None = None
                    if owned_games:
                        owned_appids = {g["appid"] for g in owned_games}
                        games_created = ensure_owned_steam_games_registered(
                            conn, owned_games, only_played=True, clock=self.server.clock
                        )
                    names_by_id = {g.id: g.name for g in list_games(conn)}
                    targets = [
                        (link.game_id, names_by_id[link.game_id], link.external_id)
                        for link in list_external_ids(conn)
                        if link.platform == "steam" and link.game_id in names_by_id
                    ]
                    if owned_appids:
                        targets = [t for t in targets if t[2] in owned_appids]
                    has_steam_defs = {
                        int(r[0])
                        for r in conn.execute(
                            "SELECT DISTINCT game_id FROM achievements WHERE game_id IS NOT NULL "
                            "AND source = 'platform_import' AND lower(coalesce(platform, '')) = 'steam'"
                        )
                    }
                    def _fetch_steam_one(
                        item: tuple[int, str, str],
                    ) -> tuple[int, list[Any] | None, str]:
                        gid_i, _gname_i, aid_i = item
                        try:
                            return gid_i, fetch_steam_achievements(
                                api_key=api_key,
                                steam_id=steam_id,
                                app_id=aid_i,
                                data_dir=data_dir,
                            ), "online"
                        except PrivacyBlockedError:
                            # Privacy blocked online -> fall back to local Steam .bin cache first so real unlocks still import!
                            try:
                                local_items = read_local_steam_achievements(aid_i, steam_id=steam_id)
                            except (LocalSteamError, ValueError, OSError):
                                local_items = []
                            if local_items:
                                return gid_i, local_items, "local_fallback"
                            if gid_i in has_steam_defs:
                                return gid_i, None, "privacy_blocked"
                            try:
                                return gid_i, fetch_steam_schema_only(
                                    api_key=api_key, app_id=aid_i, data_dir=data_dir
                                ), "privacy_schema_only"
                            except AdapterError:
                                return gid_i, None, "privacy_blocked"
                        except AdapterError:
                            return gid_i, None, "error"

                    if len(targets) > 1:
                        with concurrent.futures.ThreadPoolExecutor(
                            max_workers=min(8, len(targets))
                        ) as pool:
                            fetched_steam = list(pool.map(_fetch_steam_one, targets))
                    else:
                        fetched_steam = [_fetch_steam_one(it) for it in targets]

                    total_defs = total_new = total_already = synced_games = 0
                    privacy_blocked = 0
                    local_fallback_games = 0
                    for gid, items, status in fetched_steam:
                        if status in ("privacy_blocked", "privacy_schema_only"):
                            privacy_blocked += 1
                        elif status == "local_fallback":
                            local_fallback_games += 1
                            privacy_blocked += 1
                        if not items:
                            continue
                        s = record_imported_achievements(
                            conn,
                            game_id=gid,
                            items=items,
                            source="platform_import",
                            origin="platform_import",
                            verification_level="platform_verified",
                            adapter_id="steam",
                            clock=self.server.clock,
                        )
                        synced_games += 1
                        total_defs += s.definitions_seen
                        total_new += s.newly_unlocked
                        total_already += s.already_unlocked
                    try:
                        sync_steam_playtime(conn, api_key=api_key, data_dir=data_dir, clock=self.server.clock)
                    except (AdapterError, PluginDisabledError):
                        pass
                    if bool(body.get("cache_icons", True)):
                        cache_icons_for_database(
                            conn, cache_dir=data_dir / "cache" / "icons", platform="steam", limit=200
                        )
                    am_steam = auto_merge_duplicate_games(conn, clock=self.server.clock)
                    sync_derived_platinums(conn, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "steam_id": steam_id,
                            "synced_games": synced_games,
                            "games_created": games_created,
                            "definitions": total_defs,
                            "newly_unlocked": total_new,
                            "already_unlocked": total_already,
                            "privacy_blocked": privacy_blocked,
                            "local_fallback_games": local_fallback_games,
                            "duplicates_merged": am_steam.games_removed,
                        },
                    )
                    return
                if route == "/api/actions/sync-all":
                    data_dir = self.server.db_path.parent
                    icons_dir = data_dir / "cache" / "icons"
                    store = self.server.credential_store
                    steam_key = resolve_secret("steam_api_key", store=store)
                    npsso = resolve_secret("psn_npsso", store=store) or ""

                    # 0. Offline local AppID linking + all local achievement save folders/files
                    try:
                        link_local_steam_appids(conn, clock=self.server.clock)
                    except OSError:
                        pass
                    local_saves_new = 0
                    try:
                        wcfg = load_watcher_config(data_dir)
                        appid_dirs = list(wcfg.appid_dirs)
                        if not appid_dirs and "PYTEST_CURRENT_TEST" not in os.environ:
                            discovered_dirs = auto_discover_appid_directories(
                                conn, include_unlinked=True
                            )
                            if discovered_dirs:
                                appid_dirs = [p for p, _cnt in discovered_dirs]
                                save_watcher_config(
                                    data_dir,
                                    WatcherConfig(
                                        shadps4_dirs=wcfg.shadps4_dirs,
                                        rpcs3_dirs=wcfg.rpcs3_dirs,
                                        appid_dirs=tuple(appid_dirs),
                                        file_watchers=wcfg.file_watchers,
                                        scan_install_dirs=wcfg.scan_install_dirs,
                                    ),
                                )
                        for fw in wcfg.file_watchers:
                            try:
                                synced = sync_file_watch_spec(conn, fw, clock=self.server.clock)
                                if synced is not None:
                                    local_saves_new += synced[2].newly_unlocked
                            except (OSError, WatcherConfigError, UnknownGameError):
                                continue
                        for adir in appid_dirs:
                            try:
                                for _gid, _gn, _aid, ssum in sync_appid_directory(
                                    conn, adir, clock=self.server.clock, link_local=False
                                ):
                                    local_saves_new += ssum.newly_unlocked
                            except (OSError, WatcherConfigError):
                                continue
                        # Always check each game's own install folder (fast O(1) stat checks per game)
                        try:
                            for _gid, _gn, ssum in sync_install_dir_achievements(
                                conn, clock=self.server.clock
                            ):
                                local_saves_new += ssum.newly_unlocked
                        except OSError:
                            pass
                        # Configured shadPS4 / RPCS3 emulator folders
                        for sdir in wcfg.shadps4_dirs:
                            try:
                                for xml_path in discover_shadps4_trophy_xmls([sdir]):
                                    _gid, _gn, ssum = sync_shadps4_trophy_xml(
                                        conn,
                                        xml_path,
                                        cache_root=icons_dir,
                                        clock=self.server.clock,
                                    )
                                    local_saves_new += ssum.newly_unlocked
                            except (OSError, ShadPS4Error):
                                continue
                        for rdir in wcfg.rpcs3_dirs:
                            try:
                                for tdir in discover_rpcs3_trophy_dirs([rdir]):
                                    _gid, _gn, ssum = sync_rpcs3_trophy_dir(
                                        conn,
                                        tdir,
                                        cache_root=icons_dir,
                                        clock=self.server.clock,
                                    )
                                    local_saves_new += ssum.newly_unlocked
                            except (OSError, RPCS3Error):
                                continue
                    except (OSError, WatcherConfigError):
                        pass
                    gog_new = 0
                    if "PYTEST_CURRENT_TEST" not in os.environ:
                        try:
                            gs_gog = sync_gog_local_achievements(conn, clock=self.server.clock)
                            gog_new = gs_gog.newly_unlocked
                        except (OSError, GogLocalError):
                            pass
                        try:
                            from .elden_ring_save import sync_elden_ring_saves

                            er_res = sync_elden_ring_saves(conn, clock=self.server.clock)
                            if er_res is not None:
                                local_saves_new += er_res.newly_unlocked
                        except (OSError, sqlite3.Error):
                            pass
                        try:
                            from .game_saves import sync_known_game_saves

                            for gs in sync_known_game_saves(conn, clock=self.server.clock):
                                local_saves_new += gs.newly_unlocked
                        except (OSError, sqlite3.Error):
                            pass

                    # 1. Offline local Steam achievements (keyless) + online Steam unlocks (incl. uninstalled played games)
                    steam_local_new = 0
                    steam_local_games = 0
                    steam_games_created = 0
                    steam_privacy_blocked = 0
                    enabled_plugins_all = load_enabled_plugins(data_dir)
                    local_sid = (
                        find_local_steam_id()
                        if ("PYTEST_CURRENT_TEST" not in os.environ and steam_key and "steam" in enabled_plugins_all)
                        else None
                    )
                    owned_appids_all: set[str] | None = None
                    if local_sid and steam_key:
                        try:
                            owned_games_all = fetch_owned_steam_games(
                                steam_key, local_sid, data_dir=data_dir
                            )
                            if owned_games_all:
                                owned_appids_all = {g["appid"] for g in owned_games_all}
                                steam_games_created = ensure_owned_steam_games_registered(
                                    conn, owned_games_all, only_played=True, clock=self.server.clock
                                )
                        except (AdapterError, PluginDisabledError, OSError):
                            pass

                    names_by_id = {g.id: g.name for g in list_games(conn)}
                    steam_targets_all = [
                        (link.game_id, link.external_id)
                        for link in list_external_ids(conn)
                        if link.platform == "steam" and link.game_id in names_by_id
                    ]
                    for gid_l, aid_l in steam_targets_all:
                        try:
                            items = read_local_steam_achievements(aid_l)
                        except (LocalSteamError, ValueError, OSError):
                            continue
                        if not items:
                            continue
                        s = record_imported_achievements(
                            conn,
                            game_id=gid_l,
                            items=items,
                            source="platform_import",
                            origin="platform_import",
                            verification_level="platform_verified",
                            adapter_id="steam",
                            clock=self.server.clock,
                        )
                        steam_local_games += 1
                        steam_local_new += s.newly_unlocked

                    if local_sid and steam_key and steam_targets_all:
                        online_steam_targets = (
                            [p for p in steam_targets_all if p[1] in owned_appids_all]
                            if owned_appids_all
                            else steam_targets_all
                        )

                        def _sync_all_steam_online(pair: tuple[int, str]) -> tuple[int, list[Any] | None, bool]:
                            g_i, a_i = pair
                            try:
                                return g_i, fetch_steam_achievements(
                                    api_key=steam_key,
                                    steam_id=local_sid,
                                    app_id=a_i,
                                    data_dir=data_dir,
                                ), False
                            except PrivacyBlockedError:
                                return g_i, None, True
                            except (AdapterError, PluginDisabledError, OSError):
                                return g_i, None, False

                        if online_steam_targets:
                            with concurrent.futures.ThreadPoolExecutor(
                                max_workers=min(8, len(online_steam_targets))
                            ) as pool:
                                online_res = list(pool.map(_sync_all_steam_online, online_steam_targets))
                            for g_i, o_items, p_blocked in online_res:
                                if p_blocked:
                                    steam_privacy_blocked += 1
                                if not o_items:
                                    continue
                                s_on = record_imported_achievements(
                                    conn,
                                    game_id=g_i,
                                    items=o_items,
                                    source="platform_import",
                                    origin="platform_import",
                                    verification_level="platform_verified",
                                    adapter_id="steam",
                                    clock=self.server.clock,
                                )
                                steam_local_new += s_on.newly_unlocked

                    # 1.5. Connected PlayStation (PSN) trophies & RetroAchievements
                    psn_new = 0
                    psn_games_created = 0
                    if npsso and "psn" in enabled_plugins_all and "PYTEST_CURRENT_TEST" not in os.environ:
                        try:
                            has_any_psn = conn.execute(
                                "SELECT 1 FROM game_external_ids WHERE lower(platform) = 'psn' LIMIT 1"
                            ).fetchone()
                            if has_any_psn is None:
                                psn_sum = sync_psn_account(
                                    conn, npsso=npsso, data_dir=data_dir, clock=self.server.clock
                                )
                            else:
                                psn_sum = sync_psn_recent_delta(
                                    conn,
                                    npsso=npsso,
                                    data_dir=data_dir,
                                    recent_limit=25,
                                    clock=self.server.clock,
                                )
                            psn_new = psn_sum.newly_unlocked
                            psn_games_created = psn_sum.games_created
                        except (AdapterError, PluginDisabledError, OSError):
                            pass

                    ra_new = 0
                    ra_key = resolve_secret("ra_api_key", store=store) or ""
                    if ra_key and "retroachievements" in enabled_plugins_all and "PYTEST_CURRENT_TEST" not in os.environ:
                        try:
                            ra_user = (load_user_settings(data_dir).ra_username or "").strip()
                            if ra_user:
                                ra_sum = sync_retroachievements_account(
                                    conn,
                                    api_key=ra_key,
                                    username=ra_user,
                                    data_dir=data_dir,
                                    clock=self.server.clock,
                                )
                                ra_new = ra_sum.newly_unlocked
                        except (AdapterError, PluginDisabledError, OSError, ValueError):
                            pass

                    xbox_new = 0
                    xbox_games_created = 0
                    xbox_key = resolve_secret("xbox_api_key", store=store) or ""
                    if xbox_key and "xbox" in enabled_plugins_all and "PYTEST_CURRENT_TEST" not in os.environ:
                        try:
                            xb_sum = sync_xbox_account(
                                conn,
                                api_key=xbox_key,
                                data_dir=data_dir,
                                limit=30,
                                clock=self.server.clock,
                            )
                            xbox_new = xb_sum.newly_unlocked
                            xbox_games_created = xb_sum.games_created
                            if xb_sum.gamertag:
                                _save_account_profile(data_dir, "xbox", xb_sum.gamertag)
                        except (AdapterError, PluginDisabledError, OSError, ValueError):
                            pass

                    # 2. Combined Steam + PSN + Save-file playtime (strictly monotonic, never drops)
                    pt_steam = sync_steam_playtime(
                        conn, api_key=steam_key, data_dir=data_dir, clock=self.server.clock
                    )
                    pt_save_hours = 0.0
                    try:
                        pt_save = sync_save_playtime(
                            conn,
                            search_roots=[] if "PYTEST_CURRENT_TEST" in os.environ else None,
                            clock=self.server.clock,
                        )
                        pt_save_hours = pt_save.total_hours_synced
                    except OSError:
                        pass
                    pt_psn_hours = 0.0
                    if npsso:
                        try:
                            pt_psn = sync_psn_playtime(
                                conn, npsso=npsso, data_dir=data_dir, clock=self.server.clock
                            )
                            pt_psn_hours = pt_psn.total_hours_synced
                        except (AdapterError, PluginDisabledError):
                            pass

                    # 3. Missing global unlock rates (%) + hidden descriptions & DLC groups (incremental & fast)
                    rarity_upd = 0
                    meta_upd = 0
                    try:
                        _, sr = sync_steam_rarity_for_database(
                            conn, data_dir=data_dir, only_missing=True
                        )
                        rarity_upd += sr
                    except (AdapterError, PluginDisabledError):
                        pass
                    try:
                        _, sm = sync_steam_descriptions_and_hidden(
                            conn, data_dir=data_dir, api_key=steam_key, only_missing=True
                        )
                        meta_upd += sm
                    except (AdapterError, PluginDisabledError):
                        pass
                    if npsso:
                        try:
                            _, pr = sync_psn_rarity_for_database(
                                conn, npsso=npsso, data_dir=data_dir, only_missing=True
                            )
                            rarity_upd += pr
                        except (AdapterError, PluginDisabledError):
                            pass
                        try:
                            _, pm = sync_psn_hidden_and_descriptions(
                                conn, npsso=npsso, data_dir=data_dir, only_missing=True
                            )
                            meta_upd += pm
                            _, pg = sync_psn_trophy_groups_for_database(
                                conn, npsso=npsso, data_dir=data_dir, only_missing=True
                            )
                            meta_upd += pg
                        except (AdapterError, PluginDisabledError):
                            pass

                    # 4. Missing cover art + achievement icons
                    gi_new = 0
                    try:
                        gi = sync_game_icons(conn, cache_dir=icons_dir, download_remote=True)
                        gi_new = (
                            gi.extracted_exe
                            + gi.from_steam_cache
                            + gi.downloaded
                            + gi.from_trophy_fallback
                        )
                    except (OSError, AdapterError):
                        pass
                    ic_dl = 0
                    try:
                        ic = cache_icons_for_database(conn, cache_dir=icons_dir, limit=200)
                        ic_dl = ic.downloaded
                    except (OSError, AdapterError):
                        pass

                    am_all = auto_merge_duplicate_games(conn, clock=self.server.clock)
                    sync_derived_platinums(conn, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "local_saves_new": local_saves_new,
                            "gog_new": gog_new,
                            "steam_local_games": steam_local_games,
                            "steam_local_new": steam_local_new,
                            "steam_games_created": steam_games_created,
                            "steam_privacy_blocked": steam_privacy_blocked,
                            "psn_new": psn_new,
                            "psn_games_created": psn_games_created,
                            "ra_new": ra_new,
                            "xbox_new": xbox_new,
                            "xbox_games_created": xbox_games_created,
                            "playtime_steam_hours": round(pt_steam.total_hours_synced, 1),
                            "playtime_save_hours": round(pt_save_hours, 1),
                            "playtime_psn_hours": round(pt_psn_hours, 1),
                            "rarity_updated": rarity_upd,
                            "metadata_updated": meta_upd,
                            "game_icons_new": gi_new,
                            "icons_downloaded": ic_dl,
                            "duplicates_merged": am_all.games_removed,
                        },
                    )
                    return
                if route == "/api/actions/unlink-platform-match":
                    gid = _body_int(body, "game_id")
                    plat = _body_opt_str(body, "platform")
                    disable_auto = bool(body.get("disable_auto_match", True))
                    res = unlink_game_platform_match(
                        conn,
                        gid,
                        platform=plat,
                        disable_auto_match=disable_auto,
                    )
                    # Re-extract local .exe icon immediately (offline, no store lookup)
                    try:
                        sync_game_icons(
                            conn,
                            cache_dir=self.server.db_path.parent / "cache" / "icons",
                            game_id=gid,
                            download_remote=False,
                        )
                    except (OSError, AdapterError):
                        pass
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": res.game_id,
                            "name": res.name,
                            "external_ids_removed": res.external_ids_removed,
                            "achievements_removed": res.achievements_removed,
                            "disable_auto_match": res.disable_auto_match,
                        },
                    )
                    return
                if route == "/api/actions/sync-game":
                    gid = _body_int(body, "game_id")
                    grow = conn.execute(
                        "SELECT id, name, disable_auto_match FROM games WHERE id = ?",
                        (gid,),
                    ).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {gid}")
                    gname = str(grow["name"])
                    auto_match_disabled = bool(grow["disable_auto_match"])
                    data_dir = self.server.db_path.parent
                    icons_dir = data_dir / "cache" / "icons"
                    steam_key = resolve_secret("steam_api_key", store=self.server.credential_store)
                    npsso = resolve_secret("psn_npsso", store=self.server.credential_store) or ""
                    enabled_plugins = load_enabled_plugins(data_dir)

                    newly_unlocked = 0
                    save_files_synced = 0
                    steam_defs = 0
                    steam_newly_linked = False
                    steam_privacy_blocked = False
                    psn_defs = 0
                    guides_matched = 0
                    game_icon_updated = False
                    icons_dl = 0

                    # 0. Link local steam_appid.txt / .ini inside this game's folder first (works even for random folder names)
                    if not auto_match_disabled:
                        try:
                            link_local_steam_appids(conn, clock=self.server.clock)
                        except OSError:
                            pass

                    # 1. Steam catalog / schema sync FIRST (skipped if user unlinked a wrong store match)
                    if not auto_match_disabled:
                        try:
                            enrich = auto_enrich_game_catalogs(
                                conn,
                                [gid],
                                data_dir=data_dir,
                                api_key=steam_key,
                                clock=self.server.clock,
                            )
                            steam_defs = enrich.definitions_imported
                            steam_newly_linked = enrich.matched_appids > 0
                        except (OSError, AdapterError, PluginDisabledError):
                            pass

                    # 2. PSN trophy list sync (only if PlayStation is connected & auto-match allowed)
                    if not auto_match_disabled and npsso and "psn" in enabled_plugins:
                        try:
                            _np, _svc, defs_seen = auto_sync_psn_catalog_for_game(
                                conn,
                                game_id=gid,
                                game_name=gname,
                                npsso=npsso,
                                data_dir=data_dir,
                                clock=self.server.clock,
                            )
                            psn_defs = defs_seen
                        except (OSError, AdapterError, PluginDisabledError):
                            pass

                    # 3. Online Steam unlocks (when connected) + Local Steam .bin + ALL local save files
                    steam_links = [
                        link.external_id
                        for link in list_external_ids(conn)
                        if link.game_id == gid and link.platform == "steam"
                    ]
                    steam_link_set = set(steam_links)
                    local_sid = (
                        find_local_steam_id()
                        if ("steam" in enabled_plugins and steam_key and "PYTEST_CURRENT_TEST" not in os.environ)
                        else None
                    )
                    for aid in steam_links:
                        if local_sid and steam_key:
                            try:
                                online_items = fetch_steam_achievements(
                                    api_key=steam_key,
                                    steam_id=local_sid,
                                    app_id=aid,
                                    data_dir=data_dir,
                                )
                                if online_items:
                                    res_on = record_imported_achievements(
                                        conn,
                                        game_id=gid,
                                        items=online_items,
                                        source="platform_import",
                                        origin="platform_import",
                                        verification_level="platform_verified",
                                        adapter_id="steam",
                                        clock=self.server.clock,
                                    )
                                    newly_unlocked += res_on.newly_unlocked
                            except PrivacyBlockedError:
                                steam_privacy_blocked = True
                            except (OSError, AdapterError, PluginDisabledError):
                                pass
                        try:
                            items = read_local_steam_achievements(aid)
                            if items:
                                res = record_imported_achievements(
                                    conn,
                                    game_id=gid,
                                    items=items,
                                    source="platform_import",
                                    origin="platform_import",
                                    verification_level="platform_verified",
                                    adapter_id="steam",
                                    clock=self.server.clock,
                                )
                                newly_unlocked += res.newly_unlocked
                        except (OSError, LocalSteamError):
                            pass

                    synced_paths: set[str] = set()

                    def _sync_local_file(fpath: Path, fmt: str, wid: str) -> None:
                        nonlocal newly_unlocked, save_files_synced
                        try:
                            norm = str(fpath.resolve()).casefold()
                        except OSError:
                            norm = str(fpath).casefold()
                        if norm in synced_paths:
                            return
                        synced_paths.add(norm)
                        try:
                            spec = FileWatchSpec(id=wid, game=gname, file_path=fpath, format=fmt)
                            synced = sync_file_watch_spec(conn, spec, clock=self.server.clock)
                            if synced is not None:
                                _sgid, _sgn, ssum = synced
                                save_files_synced += 1
                                newly_unlocked += ssum.newly_unlocked
                        except (OSError, WatcherConfigError, UnknownGameError):
                            pass

                    try:
                        wcfg = load_watcher_config(data_dir)
                        for fw in wcfg.file_watchers:
                            if fw.game.casefold() == gname.casefold():
                                _sync_local_file(fw.file_path, fw.format, fw.id)
                        if wcfg.appid_dirs and steam_link_set:
                            for aid, fpath, fmt in discover_appid_achievement_files(wcfg.appid_dirs):
                                if aid in steam_link_set:
                                    _sync_local_file(fpath, fmt, f"appid_{aid}")
                    except (OSError, WatcherConfigError):
                        pass

                    try:
                        for idx, (fpath, fmt) in enumerate(find_achievement_files_for_game(conn, gid)):
                            _sync_local_file(fpath, fmt, f"auto_game_{gid}_{idx}")
                    except OSError:
                        pass

                    if "PYTEST_CURRENT_TEST" not in os.environ:
                        try:
                            from .elden_ring_save import find_elden_ring_game_id, sync_elden_ring_saves

                            if find_elden_ring_game_id(conn) == gid:
                                er_res = sync_elden_ring_saves(conn, game_id=gid, clock=self.server.clock)
                                if er_res is not None and er_res.files_scanned > 0:
                                    save_files_synced += er_res.files_scanned
                                    newly_unlocked += er_res.newly_unlocked
                        except (OSError, sqlite3.Error):
                            pass
                        try:
                            from .game_saves import sync_known_game_saves

                            for gs in sync_known_game_saves(conn, game_id=gid, clock=self.server.clock):
                                save_files_synced += gs.files_scanned
                                newly_unlocked += gs.newly_unlocked
                        except (OSError, sqlite3.Error):
                            pass

                    # 3.5. Monotonic save-file playtime check for this game (starts at save counter, never drops)
                    save_playtime_updated = False
                    try:
                        pt_s = sync_save_playtime(
                            conn,
                            game_id=gid,
                            search_roots=[] if "PYTEST_CURRENT_TEST" in os.environ else None,
                            clock=self.server.clock,
                        )
                        save_playtime_updated = pt_s.games_updated > 0
                    except OSError:
                        pass

                    # 4. Unlock guides & missable flags if this game has achievements missing guides
                    missing_guides = conn.execute(
                        "SELECT 1 FROM achievements WHERE game_id = ? AND coalesce(trim(how_to_earn), '') = '' LIMIT 1",
                        (gid,),
                    ).fetchone()
                    if missing_guides is not None:
                        try:
                            gs = sync_how_to_earn_for_game(conn, gid, data_dir=data_dir)
                            guides_matched = gs.matched
                        except (OSError, AdapterError, GuideRateLimitError, ValueError):
                            pass

                    # 5. Game cover art, hero banner, and sidebar shortcut icon
                    try:
                        before_art = conn.execute(
                            "SELECT icon_path, hero_path, sidebar_icon_path FROM games WHERE id = ?",
                            (gid,),
                        ).fetchone()
                        upgrade_art = steam_newly_linked or (
                            before_art is not None
                            and before_art["hero_path"] is None
                            and bool(steam_links)
                        )
                        gi = sync_game_icons(
                            conn,
                            cache_dir=icons_dir,
                            game_id=gid,
                            download_remote=True,
                            force=upgrade_art,
                        )
                        after_art = conn.execute(
                            "SELECT icon_path, hero_path, sidebar_icon_path FROM games WHERE id = ?",
                            (gid,),
                        ).fetchone()
                        game_icon_updated = (
                            (
                                gi.extracted_exe
                                + gi.from_steam_cache
                                + gi.downloaded
                                + gi.from_trophy_fallback
                            )
                            > 0
                            or (
                                before_art is not None
                                and after_art is not None
                                and tuple(before_art) != tuple(after_art)
                            )
                        )
                    except (OSError, AdapterError):
                        pass

                    # 6. Cache missing achievement icons for this game
                    try:
                        ic = cache_icons_for_database(
                            conn,
                            cache_dir=icons_dir,
                            game_id=gid,
                            limit=None,
                        )
                        icons_dl = ic.downloaded
                    except (OSError, AdapterError):
                        pass

                    sync_derived_platinums(conn, game_id=gid, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": gid,
                            "game_name": gname,
                            "newly_unlocked": newly_unlocked,
                            "save_files_synced": save_files_synced,
                            "save_playtime_updated": save_playtime_updated,
                            "steam_definitions": steam_defs,
                            "steam_privacy_blocked": steam_privacy_blocked,
                            "psn_definitions": psn_defs,
                            "guides_matched": guides_matched,
                            "game_icon_updated": game_icon_updated,
                            "icons_downloaded": icons_dl,
                        },
                    )
                    return
                if route == "/api/actions/sync-hoyolab-zzz":
                    raw_uid = _body_opt_str(body, "uid")
                    raw_srv = _body_opt_str(body, "server")
                    hres = sync_hoyolab_zzz_summary(
                        data_dir=self.server.db_path.parent,
                        ltuid=resolve_secret("hoyolab_ltuid") or "",
                        ltoken=resolve_secret("hoyolab_ltoken") or "",
                        uid=raw_uid,
                        server=raw_srv,
                        clock=self.server.clock,
                    )
                    if hres.nickname:
                        _save_account_profile(self.server.db_path.parent, "hoyolab", hres.nickname)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "uid": hres.uid,
                            "server": hres.server,
                            "nickname": hres.nickname,
                            "inter_knot_level": hres.inter_knot_level,
                            "achievement_count": hres.achievement_count,
                            "active_days": hres.active_days,
                            "agents_count": hres.agents_count,
                            "bangboos_count": hres.bangboos_count,
                            "world_level_name": hres.world_level_name,
                            "synced_at": hres.synced_at,
                        },
                    )
                    return
                if route == "/api/actions/sync-hoyolab":
                    data_dir = self.server.db_path.parent
                    all_res = sync_hoyolab_all_summaries(
                        data_dir=data_dir,
                        ltuid=resolve_secret("hoyolab_ltuid", store=self.server.credential_store) or "",
                        ltoken=resolve_secret("hoyolab_ltoken", store=self.server.credential_store) or "",
                        clock=self.server.clock,
                    )
                    summaries = all_res.get("summaries") if isinstance(all_res.get("summaries"), dict) else {}
                    nick = str(all_res.get("nickname") or "").strip()
                    if nick:
                        _save_account_profile(data_dir, "hoyolab", nick)
                    zzz_info = summaries.get("zzz") if isinstance(summaries.get("zzz"), dict) else {}
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "games": summaries,
                            "synced_games": all_res.get("games_synced") or sorted(summaries.keys()),
                            "nickname": nick or None,
                            **({k: v for k, v in zzz_info.items() if k != "game"}),
                        },
                    )
                    return
                if route == "/api/actions/import-xbox":
                    data_dir = self.server.db_path.parent
                    icons_dir = data_dir / "cache" / "icons"
                    raw_limit = body.get("limit")
                    limit_val: int | None = None
                    if raw_limit is not None and not isinstance(raw_limit, bool):
                        try:
                            limit_val = max(1, min(500, int(raw_limit)))
                        except (TypeError, ValueError):
                            raise ValueError("limit must be a positive integer")
                    xkey = resolve_secret("xbox_api_key", store=self.server.credential_store) or ""
                    xres = sync_xbox_account(
                        conn,
                        api_key=xkey,
                        data_dir=data_dir,
                        limit=limit_val,
                        clock=self.server.clock,
                    )
                    if xres.gamertag:
                        _save_account_profile(data_dir, "xbox", xres.gamertag)
                    icons_dl = 0
                    if body.get("cache_icons", True) and "PYTEST_CURRENT_TEST" not in os.environ:
                        try:
                            ic = cache_icons_for_database(conn, cache_dir=icons_dir, limit=200)
                            icons_dl = ic.downloaded
                        except (OSError, AdapterError):
                            pass
                    am_xb = auto_merge_duplicate_games(conn, clock=self.server.clock)
                    sync_derived_platinums(conn, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "gamertag": xres.gamertag,
                            "xuid": xres.xuid,
                            "titles_seen": xres.titles_seen,
                            "titles_synced": xres.titles_synced,
                            "games_created": xres.games_created,
                            "definitions_seen": xres.definitions_seen,
                            "newly_unlocked": xres.newly_unlocked,
                            "already_unlocked": xres.already_unlocked,
                            "skipped_errors": xres.skipped_errors,
                            "icons_downloaded": icons_dl,
                            "duplicates_merged": am_xb.games_removed,
                        },
                    )
                    return
                if route == "/api/actions/set-game-review":
                    gid = _body_int(body, "game_id")
                    has_rating = "rating" in body
                    has_notes = "notes" in body
                    if not has_rating and not has_notes:
                        raise ValueError("provide rating and/or notes")
                    new_rating, new_notes = set_game_rating_and_notes(
                        conn,
                        gid,
                        rating=body.get("rating"),
                        notes=body.get("notes"),
                        update_rating=has_rating,
                        update_notes=has_notes,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": gid,
                            "user_rating": new_rating,
                            "user_notes": new_notes,
                        },
                    )
                    return
                if route == "/api/actions/sync-playtime":
                    data_dir = self.server.db_path.parent
                    steam_res = sync_steam_playtime(
                        conn,
                        api_key=resolve_secret("steam_api_key"),
                        data_dir=data_dir,
                        clock=self.server.clock,
                    )
                    save_res = sync_save_playtime(
                        conn,
                        search_roots=[] if "PYTEST_CURRENT_TEST" in os.environ else None,
                        clock=self.server.clock,
                    )
                    psn_games = 0
                    psn_hours = 0.0
                    npsso = resolve_secret("psn_npsso") or ""
                    if npsso:
                        try:
                            psn_res = sync_psn_playtime(
                                conn,
                                npsso=npsso,
                                data_dir=data_dir,
                                clock=self.server.clock,
                            )
                            psn_games = psn_res.games_updated
                            psn_hours = psn_res.total_hours_synced
                        except (AdapterError, PluginDisabledError):
                            pass
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "steam_games": steam_res.games_updated,
                            "steam_hours": steam_res.total_hours_synced,
                            "save_games": save_res.games_updated,
                            "save_hours": save_res.total_hours_synced,
                            "psn_games": psn_games,
                            "psn_hours": psn_hours,
                        },
                    )
                    return
                if route == "/api/actions/set-platform-playtime":
                    gid = _body_int(body, "game_id")
                    plat = _body_str(body, "platform").lower()
                    raw_hours = body.get("hours", 0)
                    raw_minutes = body.get("minutes", 0)
                    if raw_hours is None:
                        raw_hours = 0
                    if raw_minutes is None:
                        raw_minutes = 0
                    if isinstance(raw_hours, bool) or not isinstance(raw_hours, (int, float)) or raw_hours < 0:
                        raise ValueError("hours must be a non-negative number")
                    if isinstance(raw_minutes, bool) or not isinstance(raw_minutes, (int, float)) or raw_minutes < 0:
                        raise ValueError("minutes must be a non-negative number")
                    grow = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {gid}")
                    total_sec = float(raw_hours) * 3600.0 + float(raw_minutes) * 60.0
                    set_game_platform_playtime(conn, gid, plat, total_sec, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": gid,
                            "name": str(grow["name"]),
                            "platform": plat,
                            "hours": round(total_sec / 3600.0, 4),
                            "playtime_seconds": round(total_sec, 1),
                        },
                    )
                    return
                if route == "/api/actions/save-settings":
                    saved = save_user_settings(self.server.db_path.parent, body)
                    self._send_json(HTTPStatus.OK, {"ok": True, "settings": saved.to_dict()})
                    return
                if route == "/api/actions/import-shadps4":
                    raw_dir = _body_opt_str(body, "directory")
                    watch = bool(body.get("watch", False))
                    saved_watch = False
                    if raw_dir and watch:
                        resolved_dir = Path(raw_dir).expanduser().resolve()
                        data_dir = self.server.db_path.parent
                        cfg = load_watcher_config(data_dir)
                        existing_dirs = list(cfg.shadps4_dirs)
                        if all(str(p).casefold() != str(resolved_dir).casefold() for p in existing_dirs):
                            existing_dirs.append(resolved_dir)
                            save_watcher_config(
                                data_dir,
                                WatcherConfig(
                                    shadps4_dirs=tuple(existing_dirs),
                                    rpcs3_dirs=cfg.rpcs3_dirs,
                                    appid_dirs=cfg.appid_dirs,
                                    file_watchers=cfg.file_watchers,
                                    scan_install_dirs=cfg.scan_install_dirs,
                                ),
                            )
                        saved_watch = True
                    roots = [Path(raw_dir)] if raw_dir else default_shadps4_roots()
                    xmls = discover_shadps4_trophy_xmls(roots)
                    results = []
                    for xml_path in xmls:
                        res = sync_shadps4_trophy_xml(
                            conn,
                            xml_path,
                            cache_root=self.server.db_path.parent / "cache" / "icons",
                            clock=self.server.clock,
                        )
                        results.append(
                            {
                                "game_id": res.game_id,
                                "game_name": res.game_name,
                                "title_id": res.title_id,
                                "definitions_seen": res.summary.definitions_seen,
                                "newly_unlocked": res.summary.newly_unlocked,
                                "icons_cached": res.icons_cached,
                            }
                        )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "catalogs_found": len(xmls),
                            "games": results,
                            "total_newly_unlocked": sum(r["newly_unlocked"] for r in results),
                            "watching": saved_watch,
                        },
                    )
                    return
                if route == "/api/actions/import-rpcs3":
                    raw_dir = _body_str(body, "directory")
                    watch = bool(body.get("watch", False))
                    saved_watch = False
                    if watch:
                        resolved_dir = Path(raw_dir).expanduser().resolve()
                        data_dir = self.server.db_path.parent
                        cfg = load_watcher_config(data_dir)
                        existing_dirs = list(cfg.rpcs3_dirs)
                        if all(str(p).casefold() != str(resolved_dir).casefold() for p in existing_dirs):
                            existing_dirs.append(resolved_dir)
                            save_watcher_config(
                                data_dir,
                                WatcherConfig(
                                    shadps4_dirs=cfg.shadps4_dirs,
                                    rpcs3_dirs=tuple(existing_dirs),
                                    appid_dirs=cfg.appid_dirs,
                                    file_watchers=cfg.file_watchers,
                                    scan_install_dirs=cfg.scan_install_dirs,
                                ),
                            )
                        saved_watch = True
                    tdirs = discover_rpcs3_trophy_dirs([Path(raw_dir)])
                    results = []
                    for tdir in tdirs:
                        res = sync_rpcs3_trophy_dir(
                            conn,
                            tdir,
                            cache_root=self.server.db_path.parent / "cache" / "icons",
                            clock=self.server.clock,
                        )
                        results.append(
                            {
                                "game_id": res.game_id,
                                "game_name": res.game_name,
                                "np_comm_id": res.np_comm_id,
                                "definitions_seen": res.summary.definitions_seen,
                                "newly_unlocked": res.summary.newly_unlocked,
                                "icons_cached": res.icons_cached,
                            }
                        )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "catalogs_found": len(tdirs),
                            "games": results,
                            "total_newly_unlocked": sum(r["newly_unlocked"] for r in results),
                            "watching": saved_watch,
                        },
                    )
                    return
                if route == "/api/actions/toggle-achievement":
                    aid = _body_int(body, "achievement_id")
                    if not isinstance(body.get("unlocked"), bool):
                        raise ValueError("unlocked must be a boolean")
                    changed, title, vlevel = manual_toggle_achievement_unlock(
                        conn, aid, unlocked=bool(body["unlocked"]), clock=self.server.clock
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "achievement_id": aid,
                            "title": title,
                            "unlocked": bool(body["unlocked"]),
                            "changed": changed,
                            "verification_level": vlevel,
                            "xp_awarded": 0,
                        },
                    )
                    return
                if route == "/api/actions/set-hint":
                    aid = _body_int(body, "achievement_id")
                    tier = body.get("tier")
                    text = _body_opt_str(body, "hint_text")
                    missable = body.get("missable")
                    is_hidden = body.get("is_hidden")
                    tags = body.get("tags")
                    if missable is not None and not isinstance(missable, bool):
                        raise ValueError("missable must be a boolean")
                    if is_hidden is not None and not isinstance(is_hidden, bool):
                        raise ValueError("is_hidden must be a boolean")
                    if tags is not None and not isinstance(tags, list):
                        raise ValueError("tags must be a list of strings")
                    if missable is not None or is_hidden is not None or tags is not None:
                        set_achievement_spoiler_meta(
                            conn,
                            aid,
                            is_hidden=is_hidden,
                            missable=missable,
                            hint_tags=tags,
                        )
                    entry = None
                    if tier is not None or text is not None:
                        if isinstance(tier, bool) or not isinstance(tier, int):
                            raise ValueError("tier must be 1, 2, or 3")
                        if not text:
                            raise ValueError("hint_text must be a non-empty string")
                        entry = set_achievement_hint(
                            conn, aid, tier=tier, hint_text=text, source="user", clock=self.server.clock
                        )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "achievement_id": aid,
                            "saved_tier": entry.tier if entry else None,
                        },
                    )
                    return
                if route == "/api/actions/import-hints":
                    pack = body.get("pack") if isinstance(body.get("pack"), dict) else body
                    summary = import_hint_pack(conn, pack, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": summary.game_id,
                            "game_name": summary.game_name,
                            "achievements_matched": summary.achievements_matched,
                            "achievements_unmatched": summary.achievements_unmatched,
                            "hints_written": summary.hints_written,
                        },
                    )
                    return
                if route == "/api/actions/fetch-game-guides":
                    gid = _body_int(body, "game_id")
                    raw_aid = body.get("achievement_id")
                    grow = conn.execute("SELECT id FROM games WHERE id = ?", (gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {gid}")
                    gs = sync_how_to_earn_for_game(conn, gid)
                    ach_how: str | None = None
                    ach_how_src: str | None = None
                    ach_missable: bool | None = None
                    if isinstance(raw_aid, int) and not isinstance(raw_aid, bool) and raw_aid > 0:
                        arow = conn.execute(
                            "SELECT how_to_earn, how_to_earn_source, missable FROM achievements WHERE id = ?",
                            (raw_aid,),
                        ).fetchone()
                        if arow is not None:
                            ach_how = arow["how_to_earn"]
                            ach_how_src = arow["how_to_earn_source"]
                            ach_missable = bool(arow["missable"])
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": gs.game_id,
                            "game_name": gs.game_name,
                            "matched": gs.matched,
                            "total_parsed": gs.total_parsed,
                            "missable_marked": gs.missable_marked,
                            "guide_title": gs.guide_title,
                            "guide_author": gs.guide_author,
                            "source_label": gs.source_label,
                            "achievement_how_to_earn": ach_how,
                            "achievement_how_to_earn_source": ach_how_src,
                            "achievement_missable": ach_missable,
                        },
                    )
                    return
                if route == "/api/actions/set-how-to-earn":
                    aid = _body_int(body, "achievement_id")
                    raw_text = body.get("text")
                    if raw_text is not None and not isinstance(raw_text, str):
                        raise ValueError("text must be a string or null")
                    saved = set_achievement_how_to_earn(conn, aid, raw_text, source="user")
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "achievement_id": aid,
                            "how_to_earn": saved,
                            "how_to_earn_source": "user" if saved else None,
                        },
                    )
                    return
                if route == "/api/actions/add-watch-file":
                    raw_fp = _body_str(body, "file_path")
                    raw_gid = body.get("game_id")
                    game_name: str | None = None
                    if raw_gid is not None and not isinstance(raw_gid, bool):
                        if not isinstance(raw_gid, int) or raw_gid <= 0:
                            raise ValueError("game_id must be a positive integer")
                        grow = conn.execute(
                            "SELECT name FROM games WHERE id = ?", (raw_gid,)
                        ).fetchone()
                        if grow is None:
                            raise UnknownGameError(f"no game with id {raw_gid}")
                        game_name = str(grow["name"])
                    else:
                        g_query = _body_str(body, "game")
                        g_obj = find_game(conn, g_query)
                        if g_obj is None:
                            raise UnknownGameError(f"no game named {g_query!r}")
                        game_name = g_obj.name
                    fpath = Path(raw_fp.strip()).expanduser().resolve()
                    raw_fmt = (_body_opt_str(body, "format") or "auto").lower()
                    if raw_fmt == "auto":
                        ext = fpath.suffix.lower()
                        if ext in (".ini", ".cfg", ".conf"):
                            fmt = "ini_map"
                        elif ext == ".txt":
                            fmt = "txt_lines"
                        else:
                            fmt = "json_map"
                    elif raw_fmt in BULK_MAP_FORMATS:
                        fmt = raw_fmt
                    else:
                        raise ValueError("format must be auto, json_map, ini_map, or txt_lines")
                    custom_id = _body_opt_str(body, "id")
                    if custom_id:
                        wid = custom_id
                    else:
                        slug = _SLUG_RE.sub("_", game_name.casefold()).strip("_")[:40] or "game"
                        wid = f"{slug}_{fmt}"
                    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$", wid):
                        raise WatcherConfigError(f"invalid watcher id {wid!r}")
                    do_sync = bool(body.get("sync", True))
                    data_dir = self.server.db_path.parent
                    cfg = load_watcher_config(data_dir)
                    spec = FileWatchSpec(id=wid, game=game_name, file_path=fpath, format=fmt)
                    updated = tuple(fw for fw in cfg.file_watchers if fw.id != spec.id) + (spec,)
                    save_watcher_config(
                        data_dir,
                        WatcherConfig(
                            shadps4_dirs=cfg.shadps4_dirs,
                            rpcs3_dirs=cfg.rpcs3_dirs,
                            appid_dirs=cfg.appid_dirs,
                            file_watchers=updated,
                            scan_install_dirs=cfg.scan_install_dirs,
                        ),
                    )
                    try:
                        exists = fpath.is_file()
                    except OSError:
                        exists = False
                    defs_seen = 0
                    newly = 0
                    already = 0
                    if do_sync and exists:
                        synced = sync_file_watch_spec(conn, spec, clock=self.server.clock)
                        if synced is not None:
                            _gid, _gn, ssum = synced
                            defs_seen = ssum.definitions_seen
                            newly = ssum.newly_unlocked
                            already = ssum.already_unlocked
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "id": spec.id,
                            "game": spec.game,
                            "file_path": str(spec.file_path),
                            "format": spec.format,
                            "exists": exists,
                            "definitions_seen": defs_seen,
                            "newly_unlocked": newly,
                            "already_unlocked": already,
                        },
                    )
                    return
                if route == "/api/actions/remove-watch-file":
                    wid = _body_str(body, "id")
                    data_dir = self.server.db_path.parent
                    cfg = load_watcher_config(data_dir)
                    remaining = tuple(fw for fw in cfg.file_watchers if fw.id != wid)
                    if len(remaining) == len(cfg.file_watchers):
                        raise WatcherConfigError(f"no file watcher with id {wid!r}")
                    save_watcher_config(
                        data_dir,
                        WatcherConfig(
                            shadps4_dirs=cfg.shadps4_dirs,
                            rpcs3_dirs=cfg.rpcs3_dirs,
                            appid_dirs=cfg.appid_dirs,
                            file_watchers=remaining,
                            scan_install_dirs=cfg.scan_install_dirs,
                        ),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "removed": wid})
                    return
                if route == "/api/actions/sync-watch-file":
                    wid = _body_str(body, "id")
                    data_dir = self.server.db_path.parent
                    cfg = load_watcher_config(data_dir)
                    target = next((fw for fw in cfg.file_watchers if fw.id == wid), None)
                    if target is None:
                        raise WatcherConfigError(f"no file watcher with id {wid!r}")
                    synced = sync_file_watch_spec(conn, target, clock=self.server.clock)
                    if synced is None:
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "id": target.id,
                                "game": target.game,
                                "definitions_seen": 0,
                                "newly_unlocked": 0,
                                "already_unlocked": 0,
                                "exists": target.file_path.is_file(),
                            },
                        )
                        return
                    _gid, _gn, ssum = synced
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "id": target.id,
                            "game": target.game,
                            "definitions_seen": ssum.definitions_seen,
                            "newly_unlocked": ssum.newly_unlocked,
                            "already_unlocked": ssum.already_unlocked,
                            "exists": True,
                        },
                    )
                    return
                if route == "/api/actions/set-game-status":
                    gid = _body_int(body, "game_id")
                    raw_status = body.get("status")
                    clean_status: str | None
                    if raw_status is None or (isinstance(raw_status, str) and not raw_status.strip()):
                        clean_status = None
                    elif isinstance(raw_status, str) and raw_status.strip().lower() in VALID_GAME_STATUSES:
                        clean_status = raw_status.strip().lower()
                    else:
                        raise ValueError(
                            f"status must be null or one of {sorted(VALID_GAME_STATUSES)}"
                        )
                    grow = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {gid}")
                    with transaction(conn):
                        conn.execute("UPDATE games SET status = ? WHERE id = ?", (clean_status, gid))
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "game_id": gid, "name": str(grow["name"]), "status": clean_status},
                    )
                    return
                if route == "/api/actions/toggle-pin":
                    aid = _body_int(body, "achievement_id")
                    if not isinstance(body.get("pinned"), bool):
                        raise ValueError("pinned must be a boolean")
                    want_pin = bool(body["pinned"])
                    arow = conn.execute(
                        "SELECT id, title, pinned FROM achievements WHERE id = ?", (aid,)
                    ).fetchone()
                    if arow is None:
                        raise UnknownAchievementError(f"no achievement with id {aid}")
                    if want_pin and not bool(arow["pinned"]):
                        cur_count = int(
                            conn.execute("SELECT COUNT(*) FROM achievements WHERE pinned = 1").fetchone()[0]
                        )
                        if cur_count >= MAX_PINNED_SHOWCASE:
                            raise ValueError(
                                f"showcase is full (maximum {MAX_PINNED_SHOWCASE} pinned trophies — unpin one first)"
                            )
                    now_iso = to_iso(self.server.clock()) if want_pin else None
                    with transaction(conn):
                        conn.execute(
                            "UPDATE achievements SET pinned = ?, pinned_at = ? WHERE id = ?",
                            (1 if want_pin else 0, now_iso, aid),
                        )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "achievement_id": aid, "title": str(arow["title"]), "pinned": want_pin},
                    )
                    return
                if route == "/api/actions/toggle-hunting":
                    aid = _body_int(body, "achievement_id")
                    if not isinstance(body.get("hunting"), bool):
                        raise ValueError("hunting must be a boolean")
                    want_hunt = bool(body["hunting"])
                    arow = conn.execute(
                        "SELECT id, title, hunting FROM achievements WHERE id = ?", (aid,)
                    ).fetchone()
                    if arow is None:
                        raise UnknownAchievementError(f"no achievement with id {aid}")
                    if want_hunt and not bool(arow["hunting"]):
                        cur_count = int(
                            conn.execute(
                                """
                                SELECT COUNT(*) FROM achievements a
                                LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
                                WHERE a.hunting = 1 AND u.achievement_id IS NULL
                                """
                            ).fetchone()[0]
                        )
                        if cur_count >= 12:
                            raise ValueError(
                                "hunting list is full (maximum 12 targets — remove one first)"
                            )
                    now_iso = to_iso(self.server.clock()) if want_hunt else None
                    with transaction(conn):
                        conn.execute(
                            "UPDATE achievements SET hunting = ?, hunting_at = ? WHERE id = ?",
                            (1 if want_hunt else 0, now_iso, aid),
                        )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "achievement_id": aid, "title": str(arow["title"]), "hunting": want_hunt},
                    )
                    return
                if route == "/api/actions/add-appid-dir":
                    raw_dir = _body_str(body, "directory")
                    resolved_dir = Path(raw_dir).expanduser().resolve()
                    do_sync = bool(body.get("sync", True))
                    data_dir = self.server.db_path.parent
                    cfg = load_watcher_config(data_dir)
                    existing = list(cfg.appid_dirs)
                    if all(str(p).casefold() != str(resolved_dir).casefold() for p in existing):
                        existing.append(resolved_dir)
                        save_watcher_config(
                            data_dir,
                            WatcherConfig(
                                shadps4_dirs=cfg.shadps4_dirs,
                                rpcs3_dirs=cfg.rpcs3_dirs,
                                appid_dirs=tuple(existing),
                                file_watchers=cfg.file_watchers,
                                scan_install_dirs=cfg.scan_install_dirs,
                            ),
                        )
                    synced_games = []
                    if do_sync and resolved_dir.is_dir():
                        for gid, gname, appid, ssum in sync_appid_directory(
                            conn, resolved_dir, clock=self.server.clock
                        ):
                            synced_games.append(
                                {
                                    "game_id": gid,
                                    "game_name": gname,
                                    "app_id": appid,
                                    "definitions_seen": ssum.definitions_seen,
                                    "newly_unlocked": ssum.newly_unlocked,
                                    "already_unlocked": ssum.already_unlocked,
                                }
                            )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "directory": str(resolved_dir),
                            "exists": resolved_dir.is_dir(),
                            "games_synced": len(synced_games),
                            "total_newly_unlocked": sum(g["newly_unlocked"] for g in synced_games),
                            "games": synced_games,
                        },
                    )
                    return
                if route == "/api/actions/remove-appid-dir":
                    raw_dir = _body_str(body, "directory")
                    target_norm = str(Path(raw_dir).expanduser().resolve()).casefold()
                    data_dir = self.server.db_path.parent
                    cfg = load_watcher_config(data_dir)
                    remaining = tuple(
                        p
                        for p in cfg.appid_dirs
                        if str(p.expanduser().resolve()).casefold() != target_norm
                        and str(p).casefold() != raw_dir.strip().casefold()
                    )
                    if len(remaining) == len(cfg.appid_dirs):
                        raise WatcherConfigError(f"no watched AppID directory matching {raw_dir!r}")
                    save_watcher_config(
                        data_dir,
                        WatcherConfig(
                            shadps4_dirs=cfg.shadps4_dirs,
                            rpcs3_dirs=cfg.rpcs3_dirs,
                            appid_dirs=remaining,
                            file_watchers=cfg.file_watchers,
                            scan_install_dirs=cfg.scan_install_dirs,
                        ),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "removed": raw_dir})
                    return
                if route == "/api/actions/set-watcher-options":
                    if not isinstance(body.get("scan_install_dirs"), bool):
                        raise ValueError("scan_install_dirs must be a boolean")
                    scan_flag = bool(body["scan_install_dirs"])
                    do_sync = bool(body.get("sync", False))
                    data_dir = self.server.db_path.parent
                    cfg = load_watcher_config(data_dir)
                    save_watcher_config(
                        data_dir,
                        WatcherConfig(
                            shadps4_dirs=cfg.shadps4_dirs,
                            rpcs3_dirs=cfg.rpcs3_dirs,
                            appid_dirs=cfg.appid_dirs,
                            file_watchers=cfg.file_watchers,
                            scan_install_dirs=scan_flag,
                        ),
                    )
                    synced_games = 0
                    total_new = 0
                    if scan_flag and do_sync:
                        for _gid, _gname, ssum in sync_install_dir_achievements(
                            conn, clock=self.server.clock
                        ):
                            synced_games += 1
                            total_new += ssum.newly_unlocked
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "scan_install_dirs": scan_flag,
                            "games_synced": synced_games,
                            "total_newly_unlocked": total_new,
                        },
                    )
                    return
                if route == "/api/actions/scan-device-achievement-files":
                    if body.get("permission_granted") is not True:
                        raise ValueError(
                            "permission required: please confirm the device scan prompt before scanning"
                        )
                    data_dir = self.server.db_path.parent
                    try:
                        link_local_steam_appids(conn, clock=self.server.clock)
                    except OSError:
                        pass
                    extra_folders = [
                        Path(p)
                        for p in load_user_settings(data_dir).game_folders
                        if isinstance(p, str) and p.strip()
                    ]
                    found_files = scan_device_achievement_files(
                        conn,
                        extra_game_folders=extra_folders,
                    )
                    cfg = load_watcher_config(data_dir)
                    appid_dirs_list = list(cfg.appid_dirs)
                    appid_dirs_norm = {
                        str(p.expanduser().resolve()).casefold() for p in appid_dirs_list
                    }
                    watchers_list = list(cfg.file_watchers)
                    watcher_paths_norm = {
                        str(fw.file_path.expanduser().resolve()).casefold() for fw in watchers_list
                    }
                    watcher_ids = {fw.id for fw in watchers_list}
                    added_appid_dirs: list[str] = []
                    watchers_added = 0
                    matched_out: list[dict[str, Any]] = []
                    unmatched_out: list[dict[str, Any]] = []
                    total_new = 0
                    synced_game_ids: set[int] = set()

                    for item in found_files:
                        # Remember any discovered numeric AppID parent folder (excluding Spacewar 480)
                        if item.appid_parent is not None and item.appid_hint != "480":
                            try:
                                p_res = item.appid_parent.resolve()
                                pk = str(p_res).casefold()
                            except OSError:
                                p_res = item.appid_parent
                                pk = str(item.appid_parent).casefold()
                            if pk not in appid_dirs_norm:
                                appid_dirs_list.append(p_res)
                                appid_dirs_norm.add(pk)
                                added_appid_dirs.append(str(p_res))

                        if item.matched_game_id is not None and item.matched_game_name:
                            # Persist a live file watcher for install-dir / folder-name matches
                            if item.match_reason in ("install_dir", "folder_name"):
                                fp_key = str(item.file_path).casefold()
                                if fp_key not in watcher_paths_norm:
                                    slug = (
                                        _SLUG_RE.sub("_", item.matched_game_name.casefold()).strip("_")[:36]
                                        or "game"
                                    )
                                    base_wid = f"dev_{slug}_{item.format}"
                                    wid = base_wid
                                    n_suffix = 2
                                    while wid in watcher_ids:
                                        wid = f"{base_wid}_{n_suffix}"
                                        n_suffix += 1
                                    watchers_list.append(
                                        FileWatchSpec(
                                            id=wid,
                                            game=item.matched_game_name,
                                            file_path=item.file_path,
                                            format=item.format,
                                        )
                                    )
                                    watcher_paths_norm.add(fp_key)
                                    watcher_ids.add(wid)
                                    watchers_added += 1

                            newly = 0
                            try:
                                spec = FileWatchSpec(
                                    id=f"devscan_{item.matched_game_id}",
                                    game=item.matched_game_name,
                                    file_path=item.file_path,
                                    format=item.format,
                                )
                                synced = sync_file_watch_spec(conn, spec, clock=self.server.clock)
                                if synced is not None:
                                    newly = synced[2].newly_unlocked
                                    total_new += newly
                                    synced_game_ids.add(item.matched_game_id)
                            except (OSError, WatcherConfigError, UnknownGameError):
                                pass

                            matched_out.append(
                                {
                                    "game_id": item.matched_game_id,
                                    "game_name": item.matched_game_name,
                                    "match_reason": item.match_reason,
                                    "path": str(item.file_path),
                                    "format": item.format,
                                    "folder_hint": item.folder_hint,
                                    "entries_total": item.entries_total,
                                    "unlocked_count": item.unlocked_count,
                                    "newly_unlocked": newly,
                                    "modified_at": item.modified_at,
                                }
                            )
                        else:
                            unmatched_out.append(
                                {
                                    "path": str(item.file_path),
                                    "format": item.format,
                                    "appid_hint": item.appid_hint,
                                    "folder_hint": item.folder_hint,
                                    "entries_total": item.entries_total,
                                    "unlocked_count": item.unlocked_count,
                                    "modified_at": item.modified_at,
                                }
                            )

                    if added_appid_dirs or watchers_added > 0:
                        save_watcher_config(
                            data_dir,
                            WatcherConfig(
                                shadps4_dirs=cfg.shadps4_dirs,
                                rpcs3_dirs=cfg.rpcs3_dirs,
                                appid_dirs=tuple(appid_dirs_list),
                                file_watchers=tuple(watchers_list),
                                scan_install_dirs=True,
                            ),
                        )
                    if total_new > 0:
                        sync_derived_platinums(conn, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "total_found": len(found_files),
                            "matched_count": len(matched_out),
                            "unmatched_count": len(unmatched_out),
                            "games_synced": len(synced_game_ids),
                            "total_newly_unlocked": total_new,
                            "added_appid_dirs": added_appid_dirs,
                            "watchers_added": watchers_added,
                            "matched_files": matched_out[:50],
                            "unmatched_files": unmatched_out[:50],
                        },
                    )
                    return
                if route == "/api/actions/auto-find-appid-dirs":
                    do_add = bool(body.get("add", True))
                    do_sync = bool(body.get("sync", True))
                    data_dir = self.server.db_path.parent
                    try:
                        link_local_steam_appids(conn, clock=self.server.clock)
                    except OSError:
                        pass
                    found_pairs = auto_discover_appid_directories(conn, include_unlinked=True)
                    added_dirs: list[str] = []
                    synced_games = 0
                    total_new = 0
                    if do_add and found_pairs:
                        cfg = load_watcher_config(data_dir)
                        existing = list(cfg.appid_dirs)
                        existing_norm = {str(p.expanduser().resolve()).casefold() for p in existing}
                        for p, _cnt in found_pairs:
                            key = str(p.resolve()).casefold()
                            if key not in existing_norm:
                                existing.append(p)
                                existing_norm.add(key)
                                added_dirs.append(str(p))
                        if added_dirs:
                            save_watcher_config(
                                data_dir,
                                WatcherConfig(
                                    shadps4_dirs=cfg.shadps4_dirs,
                                    rpcs3_dirs=cfg.rpcs3_dirs,
                                    appid_dirs=tuple(existing),
                                    file_watchers=cfg.file_watchers,
                                    scan_install_dirs=cfg.scan_install_dirs,
                                ),
                            )
                    if do_sync:
                        for p, _cnt in found_pairs:
                            for _gid, _gn, _aid, ssum in sync_appid_directory(
                                conn, p, clock=self.server.clock, link_local=False
                            ):
                                synced_games += 1
                                total_new += ssum.newly_unlocked
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "found": [{"directory": str(p), "matched_games": cnt} for p, cnt in found_pairs],
                            "added_dirs": added_dirs,
                            "games_synced": synced_games,
                            "total_newly_unlocked": total_new,
                        },
                    )
                    return
                if route == "/api/actions/find-game-achievement-file":
                    gid = _body_int(body, "game_id")
                    grow = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {gid}")
                    hits = find_achievement_files_for_game(conn, gid)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": gid,
                            "game_name": str(grow["name"]),
                            "files": [{"file_path": str(p), "format": fmt} for p, fmt in hits],
                        },
                    )
                    return
                if route == "/api/actions/browse-achievement-file":
                    raw_title = _body_opt_str(body, "title") or "Select local achievement file"
                    picked = browse_achievement_file_dialog(title=raw_title)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "supported": sys.platform == "win32",
                            "file_path": str(picked) if picked is not None else None,
                        },
                    )
                    return
                if route == "/api/actions/browse-folder":
                    raw_title = _body_opt_str(body, "title") or "Select folder"
                    picked = browse_folder_dialog(title=raw_title)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "supported": sys.platform == "win32",
                            "folder_path": str(picked) if picked is not None else None,
                        },
                    )
                    return
                if route == "/api/actions/add-game-folder":
                    raw_dir = _body_str(body, "directory")
                    fp = Path(raw_dir).expanduser()
                    if not fp.is_dir():
                        raise ValueError(f"folder not found: {raw_dir}")
                    resolved = str(fp.resolve())
                    cur = load_user_settings(self.server.db_path.parent)
                    updated = save_user_settings(
                        self.server.db_path.parent,
                        {"game_folders": list(cur.game_folders) + [resolved]},
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "directory": resolved, "game_folders": list(updated.game_folders)},
                    )
                    return
                if route == "/api/actions/remove-game-folder":
                    raw_dir = _body_str(body, "directory")
                    cur = load_user_settings(self.server.db_path.parent)
                    needle = raw_dir.strip().casefold()
                    kept = [p for p in cur.game_folders if p.strip().casefold() != needle]
                    updated = save_user_settings(
                        self.server.db_path.parent,
                        {"game_folders": kept},
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "game_folders": list(updated.game_folders)},
                    )
                    return
                if route == "/api/actions/set-game-category":
                    gid = _body_int(body, "game_id")
                    cat = _body_str(body, "category").lower()
                    grow = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {gid}")
                    with transaction(conn):
                        set_game_category(conn, gid, cat)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "game_id": gid, "name": str(grow["name"]), "category": cat},
                    )
                    return
                if route == "/api/actions/set-game-hidden":
                    gid = _body_int(body, "game_id")
                    raw_hidden = body.get("hidden")
                    if not isinstance(raw_hidden, bool):
                        raise ValueError("hidden must be a boolean")
                    grow = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {gid}")
                    with transaction(conn):
                        final_hidden = set_game_hidden(conn, gid, raw_hidden)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "game_id": gid, "name": str(grow["name"]), "hidden": final_hidden},
                    )
                    return
                if route == "/api/actions/classify-apps":
                    moved = reclassify_known_apps(conn)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "reclassified": moved, "count": len(moved)},
                    )
                    return
                if route == "/api/actions/set-game-devices":
                    gid = _body_int(body, "game_id")
                    raw_devs = body.get("devices")
                    if raw_devs is not None and not isinstance(raw_devs, list):
                        raise ValueError("devices must be a list of device codes or null")
                    grow = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
                    if grow is None:
                        raise UnknownGameError(f"no game with id {gid}")
                    with transaction(conn):
                        saved_devs = set_game_devices(conn, gid, raw_devs)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "game_id": gid,
                            "name": str(grow["name"]),
                            "devices": saved_devs,
                        },
                    )
                    return
                if route == "/api/actions/start-run":
                    gid = _body_int(body, "game_id")
                    run_name = _body_opt_str(body, "name")
                    run = start_game_run(conn, gid, name=run_name, clock=self.server.clock)
                    self._send_json(HTTPStatus.OK, {"ok": True, "run": run.to_dict()})
                    return
                if route == "/api/actions/end-run":
                    rid = _body_int(body, "run_id")
                    res = end_game_run(conn, rid, clock=self.server.clock)
                    self._send_json(HTTPStatus.OK, {"ok": True, "run": res})
                    return
                if route == "/api/actions/delete-run":
                    rid = _body_int(body, "run_id")
                    res = delete_game_run(conn, rid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "deleted": res})
                    return
                if route == "/api/actions/toggle-run-unlock":
                    rid = _body_int(body, "run_id")
                    aid = _body_int(body, "achievement_id")
                    if not isinstance(body.get("unlocked"), bool):
                        raise ValueError("unlocked must be a boolean")
                    want_un = bool(body["unlocked"])
                    res = toggle_run_unlock(conn, rid, aid, unlocked=want_un, clock=self.server.clock)
                    # Fire native desktop overlay popup when re-unlocking in desktop notification mode
                    if want_un and "PYTEST_CURRENT_TEST" not in os.environ:
                        try:
                            data_dir = self.server.db_path.parent
                            us = load_user_settings(data_dir)
                            if us.notification_mode == "desktop":
                                import threading
                                from .notifications import UnlockNotification, default_notifier

                                grow = conn.execute(
                                    "SELECT name FROM games WHERE id = ?", (res["game_id"],)
                                ).fetchone()
                                arow = conn.execute(
                                    "SELECT description, icon_path FROM achievements WHERE id = ?",
                                    (aid,),
                                ).fetchone()
                                icon_file = None
                                if arow and arow["icon_path"]:
                                    cand = data_dir / "cache" / "icons" / str(arow["icon_path"])
                                    if cand.is_file():
                                        icon_file = str(cand)
                                gname_n = str(grow["name"]) if grow else "Replay Run"
                                notes = [
                                    UnlockNotification(
                                        title=str(res["title"]),
                                        game_name=f"{gname_n} · {res['run_name']}",
                                        description=(str(arow["description"]) if arow and arow["description"] else None),
                                        grade=res.get("grade"),
                                        xp=0,
                                        icon_path=icon_file,
                                        sound_enabled=bool(us.sound_enabled),
                                        position=str(us.notification_position or "bottom-right"),
                                    )
                                ]
                                plat_aw = res.get("platinum_awarded")
                                if isinstance(plat_aw, dict):
                                    notes.append(
                                        UnlockNotification(
                                            title=str(plat_aw.get("title") or "Platinum"),
                                            game_name=f"{gname_n} · {res['run_name']}",
                                            description=plat_aw.get("description"),
                                            grade="platinum",
                                            xp=0,
                                            icon_path=icon_file,
                                            sound_enabled=bool(us.sound_enabled),
                                            position=str(us.notification_position or "bottom-right"),
                                        )
                                    )
                                notifier = default_notifier()
                                threading.Thread(
                                    target=lambda items=notes: [notifier.notify(x) for x in items],
                                    daemon=True,
                                ).start()
                        except Exception:
                            pass
                    self._send_json(HTTPStatus.OK, res)
                    return
                if route == "/api/actions/create-collection":
                    cname = _body_str(body, "name")
                    ccolor = _body_opt_str(body, "color") or "accent"
                    col = create_collection(conn, cname, color=ccolor, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "collection": {
                                "id": col.id,
                                "name": col.name,
                                "color": col.color,
                                "game_ids": list(col.game_ids),
                            },
                        },
                    )
                    return
                if route == "/api/actions/delete-collection":
                    cid = _body_int(body, "collection_id")
                    deleted_name = delete_collection(conn, cid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "deleted": deleted_name})
                    return
                if route == "/api/actions/set-game-collections":
                    gid = _body_int(body, "game_id")
                    raw_cids = body.get("collection_ids")
                    if not isinstance(raw_cids, list) or not all(
                        isinstance(x, int) and not isinstance(x, bool) for x in raw_cids
                    ):
                        raise ValueError("collection_ids must be a list of integers")
                    saved_cids = set_game_collections(conn, gid, raw_cids, clock=self.server.clock)
                    self._send_json(HTTPStatus.OK, {"ok": True, "game_id": gid, "collection_ids": saved_cids})
                    return
                if route == "/api/actions/import-friend":
                    snap_payload = body.get("snapshot")
                    if snap_payload is None:
                        raise ValueError("snapshot is required")
                    fp = import_friend_snapshot(conn, snap_payload, clock=self.server.clock)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "friend": {
                                "id": fp.id,
                                "display_name": fp.display_name,
                                "level": fp.level,
                                "rank_title": fp.rank_title,
                                "total_xp": fp.total_xp,
                                "total_unlocked": fp.total_unlocked,
                                "platinums": fp.platinums,
                                "games_count": fp.games_count,
                            },
                        },
                    )
                    return
                if route == "/api/actions/delete-friend":
                    fid = _body_int(body, "friend_id")
                    removed_name = delete_friend_profile(conn, fid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "deleted": removed_name})
                    return
                if route == "/api/actions/import-ra":
                    data_dir = self.server.db_path.parent
                    api_key = resolve_secret("ra_api_key", store=self.server.credential_store) or ""
                    if not api_key:
                        raise AdapterError(
                            "RetroAchievements API key not saved yet — paste your Web API key above first."
                        )
                    us = load_user_settings(data_dir)
                    ra_user = (_body_opt_str(body, "username") or us.ra_username or "").strip()
                    if not ra_user:
                        raise ValueError("Enter your RetroAchievements username first.")
                    if ra_user != us.ra_username:
                        save_user_settings(data_dir, {"ra_username": ra_user})
                        _save_account_profile(data_dir, "retroachievements", ra_user)
                    res = sync_retroachievements_account(
                        conn,
                        api_key=api_key,
                        username=ra_user,
                        data_dir=data_dir,
                        count=25,
                        clock=self.server.clock,
                    )
                    icons_dl = 0
                    if bool(body.get("cache_icons", True)) and res.definitions_seen > 0:
                        ic = cache_icons_for_database(
                            conn,
                            cache_dir=data_dir / "cache" / "icons",
                            platform="retroachievements",
                            limit=200,
                        )
                        icons_dl = ic.downloaded
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "username": res.username,
                            "games_synced": res.games_synced,
                            "games_created": res.games_created,
                            "definitions_seen": res.definitions_seen,
                            "newly_unlocked": res.newly_unlocked,
                            "already_unlocked": res.already_unlocked,
                            "icons_downloaded": icons_dl,
                        },
                    )
                    return
            finally:
                conn.close()
        except UnknownAchievementError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except (
            AdapterError,
            BrowserAuthError,
            PluginDisabledError,
            TrayError,
            RegistryError,
            RunError,
            CollectionError,
            FriendSnapshotError,
            PortableBuildError,
            UnknownGameError,
            LocalSteamError,
            GogLocalError,
            ShadPS4Error,
            RPCS3Error,
            HintError,
            WatcherConfigError,
            ValueError,
        ) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except BackupError as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
        except sqlite3.Error as exc:
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Another sync is currently finishing — wait a few seconds and try again."},
                )
            else:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "database error"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc) or "unexpected server error"})

    # -- security & I/O helpers ---------------------------------------------

    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self.server.allowed_hosts

    def _origin_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin != f"http://{host}":
            return False
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in {"same-origin", "none"}:
            return False
        return True

    def _csrf_valid(self) -> bool:
        supplied = self.headers.get("X-CSRF-Token") or ""
        return bool(supplied) and hmac.compare_digest(
            supplied.encode("utf-8"), self.server.csrf_token.encode("utf-8")
        )

    def _read_json_body(self, *, max_bytes: int = MAX_ACTION_BODY_BYTES) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length") or "0"
        if not raw_len.isdigit():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
            return None
        length = int(raw_len)
        if length > max_bytes:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": f"request body exceeds {max_bytes} bytes"},
            )
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON body"})
            return None
        if not isinstance(data, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON body must be an object"})
            return None
        return data

    def _api_read(self, build, query_string: str) -> None:
        query = parse_qs(query_string, keep_blank_values=True)
        try:
            conn = _read_connection(self.server.db_path)
        except sqlite3.Error:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "database unavailable"})
            return
        try:
            payload = build(conn, query)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        except (ProviderError, sqlite3.Error):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "backend error"})
            return
        finally:
            conn.close()
        self._send_json(HTTPStatus.OK, payload)

    def _send_json(self, status: HTTPStatus, payload: Any, extra: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _send(
        self, status: HTTPStatus, body: bytes, content_type: str, extra: dict[str, str] | None = None
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in {**SECURITY_HEADERS, **(extra or {})}.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # Browser closed or refreshed the tab mid-response — harmless.
            return

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _body_str(body: dict[str, Any], field: str) -> str:
    val = body.get(field)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return val.strip()


def _body_opt_str(body: dict[str, Any], field: str) -> str | None:
    val = body.get(field)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"{field} must be a string")
    return val.strip() or None


def _body_int(body: dict[str, Any], field: str) -> int:
    val = body.get(field)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{field} must be an integer")
    return val
