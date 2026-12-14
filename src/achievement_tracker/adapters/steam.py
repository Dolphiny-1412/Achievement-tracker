"""Read-only Steam Web API adapter (Layer 3, disabled by default).

Uses:
* ``ISteamUserStats/GetSchemaForGame/v2`` (global titles & descriptions)
* ``ISteamUserStats/GetPlayerAchievements/v1`` (player unlock state & timestamps)

Non-negotiable: strictly read-only. Never writes to Steam. Requires a
user-supplied API key (via ``STEAM_API_KEY`` or Windows Credential Manager) and
a Steam profile with *My Profile* and *Game details* set to Public.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from ..plugins import BUILTIN_MANIFESTS, ImportedAchievement, require_plugin_enabled
from . import AdapterError, HttpFetcher, PrivacyBlockedError, UrllibFetcher, parse_json_body

STEAM_HOST = "api.steampowered.com"
STEAM_STORE_HOST = "store.steampowered.com"
_SCHEMA_URL = f"https://{STEAM_HOST}/ISteamUserStats/GetSchemaForGame/v2/"
_PLAYER_URL = f"https://{STEAM_HOST}/ISteamUserStats/GetPlayerAchievements/v1/"
_GLOBAL_PCT_URL = f"https://{STEAM_HOST}/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/"
_STORE_SEARCH_URL = f"https://{STEAM_STORE_HOST}/api/storesearch/"
_VERSION_SUFFIX_RE = re.compile(r"\s+v?\d+(?:\.\d+)+$", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class SteamStoreMatch:
    app_id: str
    name: str


def _norm_store_title(title: str) -> str:
    cleaned = title.replace("™", "").replace("®", "").replace("©", "").strip()
    cleaned = _VERSION_SUFFIX_RE.sub("", cleaned).strip()
    return _PUNCT_RE.sub(" ", cleaned.casefold()).strip()


def search_steam_app_by_title(
    title: str,
    *,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> SteamStoreMatch | None:
    """Look up an exact normalized title match on Steam's public Store Search API.

    Strictly read-only and requires the ``steam`` plugin to be enabled so
    offline-first guarantees are never broken unexpectedly.
    """
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    want = _norm_store_title(title)
    if not want:
        return None
    query_term = _VERSION_SUFFIX_RE.sub("", title.replace("™", "").replace("®", "").strip()).strip()
    http = fetcher or UrllibFetcher(frozenset({STEAM_STORE_HOST}))
    url = f"{_STORE_SEARCH_URL}?{urlencode({'term': query_term, 'l': 'english', 'cc': 'US'})}"
    resp = http.get(url)
    if resp.status != 200:
        raise AdapterError(f"Steam Store Search returned HTTP {resp.status}")
    data = parse_json_body(resp)
    raw_items = data.get("items") or []
    if not isinstance(raw_items, list):
        return None

    exact: list[SteamStoreMatch] = []
    seen_ids: set[str] = set()
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") not in (None, "app"):
            continue
        raw_id = entry.get("id")
        raw_name = entry.get("name")
        if raw_id is None or not isinstance(raw_name, str):
            continue
        aid = str(raw_id).strip()
        if not aid.isdigit() or aid in seen_ids:
            continue
        if _norm_store_title(raw_name) == want:
            seen_ids.add(aid)
            exact.append(SteamStoreMatch(app_id=aid, name=raw_name.strip()))
    if len(exact) == 1:
        return exact[0]
    return None


@dataclass(frozen=True)
class CatalogEnrichSummary:
    checked: int
    matched_appids: int
    schemas_synced: int
    definitions_imported: int
    unmatched: int


def auto_enrich_game_catalogs(
    conn,
    game_ids: list[int],
    *,
    data_dir: Path,
    api_key: str | None = None,
    delay: float = 0.15,
    search_fn=None,
    schema_fn=None,
    local_reader=None,
    clock=None,
) -> CatalogEnrichSummary:
    """Automatically attach real Steam achievement definitions to newly scanned/added games.

    Offline-first & graceful:
    1. Always tries Steam's local offline ``appcache/stats/*.bin`` first for any
       game that already has a linked Steam AppID (including ``steam_appid.txt``).
    2. Only if the optional ``steam`` plugin is enabled by the user: looks up
       exact normalized title matches for unlinked games on Steam Store Search
       and (when an API key is configured) fetches real schemas via
       ``GetSchemaForGame/v2``.
    3. Network/offline errors are swallowed per-game so scanning never fails offline.
    """
    import time

    from ..plugins import PluginDisabledError, load_enabled_plugins
    from ..registry import RegistryError, list_external_ids, list_games, set_external_id
    from ..steam_local import LocalSteamError, read_local_steam_achievements
    from ..timeutil import utc_now
    from ..unlocks import record_imported_achievements

    clk = clock or utc_now
    do_search = search_fn or search_steam_app_by_title
    do_schema = schema_fn or fetch_steam_schema_only
    do_local = local_reader or read_local_steam_achievements

    games_by_id = {g.id: g for g in list_games(conn)}
    steam_enabled = "steam" in load_enabled_plugins(data_dir)
    matched_appids = 0
    schemas_synced = 0
    definitions_imported = 0
    unmatched = 0
    checked = 0
    online_lookups = 0

    for gid in dict.fromkeys(game_ids):
        game = games_by_id.get(gid)
        if game is None:
            continue
        checked += 1

        # Skip games that already have platform_import achievement definitions
        existing_defs = int(
            conn.execute(
                "SELECT count(*) FROM achievements WHERE game_id = ? AND source = 'platform_import'",
                (gid,),
            ).fetchone()[0]
        )
        links = [e for e in list_external_ids(conn, game_id=gid) if e.platform == "steam"]
        appid = links[0].external_id if links else None

        # Step 1: Offline local Steam .bin check (zero network, zero key)
        if appid and existing_defs == 0:
            try:
                local_items = do_local(appid)
            except (LocalSteamError, OSError):
                local_items = []
            if local_items:
                s = record_imported_achievements(
                    conn,
                    game_id=gid,
                    items=local_items,
                    source="platform_import",
                    origin="platform_import",
                    verification_level="platform_verified",
                    adapter_id="steam",
                    clock=clk,
                )
                schemas_synced += 1
                definitions_imported += s.definitions_seen
                existing_defs = s.definitions_seen

        # Step 2: Optional online Store Search + GetSchemaForGame (only when steam plugin enabled)
        if not steam_enabled:
            if not appid:
                unmatched += 1
            continue

        if not appid:
            if online_lookups > 0 and delay > 0:
                time.sleep(delay)
            online_lookups += 1
            try:
                hit = do_search(game.name, data_dir=data_dir)
            except (AdapterError, PluginDisabledError, OSError):
                hit = None
            if hit is None:
                unmatched += 1
                continue
            try:
                set_external_id(conn, gid, "steam", hit.app_id, clock=clk)
                appid = hit.app_id
                matched_appids += 1
            except RegistryError:
                unmatched += 1
                continue

        if appid and existing_defs == 0 and api_key:
            try:
                items = do_schema(api_key=api_key, app_id=appid, data_dir=data_dir)
            except (AdapterError, PluginDisabledError, OSError):
                items = []
            if items:
                s = record_imported_achievements(
                    conn,
                    game_id=gid,
                    items=items,
                    source="platform_import",
                    origin="platform_import",
                    verification_level="platform_verified",
                    adapter_id="steam",
                    clock=clk,
                )
                schemas_synced += 1
                definitions_imported += s.definitions_seen

    return CatalogEnrichSummary(
        checked=checked,
        matched_appids=matched_appids,
        schemas_synced=schemas_synced,
        definitions_imported=definitions_imported,
        unmatched=unmatched,
    )


def _validate_id(value: str | int, label: str) -> str:
    clean = str(value).strip()
    if not clean.isdigit():
        raise ValueError(f"{label} must be numeric, got {value!r}")
    return clean


def _clean_steam_icon_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    clean = raw.strip()
    # Some Steam schemas omit the filename for missing gray icons (e.g. ".../apps/367520/")
    if not clean or clean.endswith("/"):
        return None
    return clean


def _parse_schema(data: dict[str, Any]) -> dict[str, tuple[str, str | None, str | None, str | None, bool]]:
    """Map Steam ``apiname`` -> ``(displayName, description, icon_url, icon_locked_url, is_hidden)``."""
    game = data.get("game") or {}
    stats = game.get("availableGameStats") or {}
    items = stats.get("achievements") or []
    result: dict[str, tuple[str, str | None, str | None, str | None, bool]] = {}
    if isinstance(items, list):
        for entry in items:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("name") or "").strip()
            if not key:
                continue
            title = str(entry.get("displayName") or key).strip()
            raw_desc = entry.get("description")
            desc = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
            icon = _clean_steam_icon_url(entry.get("icon"))
            icongray = _clean_steam_icon_url(entry.get("icongray"))
            is_hidden = bool(entry.get("hidden"))
            result[key] = (title, desc, icon, icongray, is_hidden)
    return result


def fetch_steam_global_rarity(
    app_id: int | str,
    *,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> dict[str, float]:
    """Fetch official global Steam unlock percentages (0.0..100.0) without an API key."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    aid = _validate_id(app_id, "app_id")
    http = fetcher or UrllibFetcher(frozenset({STEAM_HOST}))
    url = f"{_GLOBAL_PCT_URL}?{urlencode({'gameid': aid})}"
    resp = http.get(url)
    if resp.status != 200:
        return {}
    try:
        data = parse_json_body(resp)
    except AdapterError:
        return {}
    container = data.get("achievementpercentages")
    raw_list = container.get("achievements") if isinstance(container, dict) else None
    if not isinstance(raw_list, list):
        return {}
    out: dict[str, float] = {}
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        raw_pct = entry.get("percent")
        if not name or raw_pct is None or isinstance(raw_pct, bool):
            continue
        try:
            pct = round(float(raw_pct), 2)
        except (TypeError, ValueError):
            continue
        if 0.0 <= pct <= 100.0:
            out[name] = pct
    return out


def sync_steam_rarity_for_database(
    conn,
    *,
    data_dir: Path,
    game_id: int | None = None,
    limit: int | None = None,
    rarity_fn=None,
) -> tuple[int, int]:
    """Backfill ``rarity_percent`` for Steam-linked games. Returns ``(games_updated, rows_updated)``."""
    from ..db import transaction
    from ..registry import list_external_ids

    fetch_fn = rarity_fn or fetch_steam_global_rarity
    links = [
        e
        for e in list_external_ids(conn, game_id=game_id)
        if e.platform == "steam"
    ]
    if limit is not None:
        links = links[: max(0, limit)]

    games_updated = 0
    rows_updated = 0
    for link in links:
        pct_map = fetch_fn(link.external_id, data_dir=data_dir)
        if not pct_map:
            continue
        changed_game = 0
        with transaction(conn):
            for apiname, pct in pct_map.items():
                cur = conn.execute(
                    """
                    UPDATE achievements
                    SET rarity_percent = ?
                    WHERE game_id = ? AND source = 'platform_import' AND lower(coalesce(platform, '')) = 'steam'
                      AND key = ?
                    """,
                    (pct, link.game_id, apiname),
                )
                changed_game += cur.rowcount
        if changed_game > 0:
            games_updated += 1
            rows_updated += changed_game
    return games_updated, rows_updated


def fetch_steam_schema_only(
    *,
    api_key: str,
    app_id: int | str,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> list[ImportedAchievement]:
    """Fetch only global achievement definitions & icon URLs (never blocked by privacy)."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    if not api_key or not api_key.strip():
        raise AdapterError("Steam Web API key is missing (set STEAM_API_KEY or save via secret set)")
    aid = _validate_id(app_id, "app_id")
    http = fetcher or UrllibFetcher(frozenset({STEAM_HOST}))
    schema_url = f"{_SCHEMA_URL}?{urlencode({'key': api_key.strip(), 'appid': aid, 'l': 'english'})}"
    resp = http.get(schema_url)
    if resp.status == 403:
        raise AdapterError("Steam rejected the API key (HTTP 403)")
    if resp.status != 200:
        raise AdapterError(f"Steam GetSchemaForGame returned HTTP {resp.status}")
    schema_map = _parse_schema(parse_json_body(resp))
    try:
        rarity_map = fetch_steam_global_rarity(aid, data_dir=data_dir, fetcher=http)
    except AdapterError:
        rarity_map = {}
    return [
        ImportedAchievement(
            key=key,
            title=title,
            description=desc,
            achieved=False,
            unlocked_at=None,
            payload={"steam_appid": int(aid)},
            platform="steam",
            icon_url=icon,
            icon_locked_url=icongray,
            is_hidden=is_hidden,
            rarity_percent=rarity_map.get(key),
        )
        for key, (title, desc, icon, icongray, is_hidden) in schema_map.items()
    ]


def fetch_steam_achievements(
    *,
    api_key: str,
    steam_id: str,
    app_id: int | str,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> list[ImportedAchievement]:
    """Fetch read-only Steam achievements for one user + AppID.

    Raises :class:`PluginDisabledError` if the ``steam`` plugin is not enabled,
    and :class:`PrivacyBlockedError` if Steam reports the profile or Game
    details are private.
    """
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    if not api_key or not api_key.strip():
        raise AdapterError("Steam Web API key is missing (set STEAM_API_KEY or save via secret set)")
    sid = _validate_id(steam_id, "steam_id")
    aid = _validate_id(app_id, "app_id")
    http = fetcher or UrllibFetcher(frozenset({STEAM_HOST}))

    # 1. Global schema (titles & descriptions; not affected by user privacy)
    schema_url = f"{_SCHEMA_URL}?{urlencode({'key': api_key.strip(), 'appid': aid, 'l': 'english'})}"
    schema_resp = http.get(schema_url)
    if schema_resp.status == 403:
        raise AdapterError("Steam rejected the API key (HTTP 403)")
    schema_map: dict[str, tuple[str, str | None, str | None, str | None, bool]] = {}
    if schema_resp.status == 200:
        schema_map = _parse_schema(parse_json_body(schema_resp))
    try:
        rarity_map = fetch_steam_global_rarity(aid, data_dir=data_dir, fetcher=http)
    except AdapterError:
        rarity_map = {}

    # 2. Player unlocks (subject to Steam profile + Game details privacy)
    player_url = f"{_PLAYER_URL}?{urlencode({'key': api_key.strip(), 'steamid': sid, 'appid': aid, 'l': 'english'})}"
    player_resp = http.get(player_url)
    if player_resp.status == 403:
        raise PrivacyBlockedError(
            "Steam returned HTTP 403: verify your API key and ensure both 'My Profile' "
            "and 'Game details' are set to Public in Steam Privacy Settings"
        )

    data = parse_json_body(player_resp)
    stats = data.get("playerstats")
    if not isinstance(stats, dict):
        raise AdapterError(f"unexpected Steam response format (HTTP {player_resp.status})")

    if stats.get("success") is False:
        err = str(stats.get("error") or "unknown Steam error")
        if "not public" in err.lower() or "private" in err.lower():
            raise PrivacyBlockedError(
                f"Steam blocked read ({err}): set 'My Profile' and 'Game details' to Public"
            )
        raise AdapterError(f"Steam API error: {err}")

    if player_resp.status != 200:
        raise AdapterError(f"Steam API returned HTTP {player_resp.status}")

    raw_list = stats.get("achievements") or []
    if not isinstance(raw_list, list):
        return []

    imported: list[ImportedAchievement] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        apiname = str(item.get("apiname") or "").strip()
        if not apiname:
            continue
        achieved = bool(item.get("achieved"))
        schema_title, schema_desc, icon_url, icon_locked_url, is_hidden = schema_map.get(
            apiname, (apiname, None, None, None, False)
        )
        title = str(item.get("name") or schema_title).strip() or apiname
        desc = item.get("description")
        description = str(desc).strip() if isinstance(desc, str) and desc.strip() else schema_desc
        unlocked_at: datetime | None = None
        unlock_epoch = item.get("unlocktime")
        if achieved and isinstance(unlock_epoch, (int, float)) and unlock_epoch > 0:
            unlocked_at = datetime.fromtimestamp(int(unlock_epoch), tz=timezone.utc)
        imported.append(
            ImportedAchievement(
                key=apiname,
                title=title,
                description=description,
                achieved=achieved,
                unlocked_at=unlocked_at,
                payload={"steam_appid": int(aid)},
                platform="steam",
                icon_url=icon_url,
                icon_locked_url=icon_locked_url,
                is_hidden=is_hidden,
                rarity_percent=rarity_map.get(apiname),
            )
        )
    return imported
