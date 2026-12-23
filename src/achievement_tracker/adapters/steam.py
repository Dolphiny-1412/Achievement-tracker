"""Read-only Steam Web API adapter (Layer 3, disabled by default).

Uses:
* ``ISteamUserStats/GetSchemaForGame/v2`` (global titles & descriptions)
* ``ISteamUserStats/GetPlayerAchievements/v1`` (player unlock state & timestamps)

Non-negotiable: strictly read-only. Never writes to Steam. Requires a
user-supplied API key (via ``STEAM_API_KEY`` or Windows Credential Manager) and
a Steam profile with *My Profile* and *Game details* set to Public.
"""

from __future__ import annotations

import concurrent.futures
import difflib
import re
import unicodedata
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
_OWNED_GAMES_URL = f"https://{STEAM_HOST}/IPlayerService/GetOwnedGames/v1/"
_PLAYER_SUMMARIES_URL = f"https://{STEAM_HOST}/ISteamUser/GetPlayerSummaries/v2/"
_GAME_ACHIEVEMENTS_V1_URL = f"https://{STEAM_HOST}/IPlayerService/GetGameAchievements/v1/"
_STORE_SEARCH_URL = f"https://{STEAM_STORE_HOST}/api/storesearch/"
_STORE_APPDETAILS_URL = f"https://{STEAM_STORE_HOST}/api/appdetails"
_VERSION_SUFFIX_RE = re.compile(r"[\s._-]+v?\d+(?:\.\d+)+.*$", re.IGNORECASE)
_EDITION_NOISE_RE = re.compile(
    r"\b(?:incl\.?\s*all\s*dlc|all\s*dlc|goty|game\s+of\s+the\s+year(?:\s+edition)?|"
    r"complete\s+edition|definitive\s+edition|collector'?s\s+edition|enhanced\s+edition|"
    r"anniversary\s+edition|director'?s?\s+cut|hd\s+remaster(?:ed)?|remastered|"
    r"deluxe\s+edition|ultimate\s+edition|build\s+\d+)\b",
    re.IGNORECASE,
)
_NON_BASE_KEYWORDS = (
    "demo",
    "soundtrack",
    "ost",
    "artbook",
    "art book",
    "wallpaper",
    "dedicated server",
    "playtest",
    "supporter pack",
    "season pass",
    "upgrade pack",
    "dlc",
)
_PUNCT_RE = re.compile(r"[^a-z0-9]+")
_SEQUEL_TOKEN_RE = re.compile(r"\b(?:\d+|ii|iii|iv|v|vi|vii|viii|ix|x)\b")


@dataclass(frozen=True)
class SteamStoreMatch:
    app_id: str
    name: str


def _norm_store_title(title: str, *, strip_editions: bool = False) -> str:
    s = (
        title.replace("™", "")
        .replace("®", "")
        .replace("©", "")
        .replace("\u2019", "")
        .replace("\u2018", "")
        .replace("'", "")
        .strip()
    )
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    s = _VERSION_SUFFIX_RE.sub("", s).strip()
    s = _PUNCT_RE.sub(" ", s.casefold()).strip()
    if strip_editions:
        s = _EDITION_NOISE_RE.sub(" ", s)
        s = re.sub(r"\s+", " ", s).strip()
    return s


def _clean_search_term(title: str, *, strip_editions: bool = False) -> str:
    s = title.replace("™", "").replace("®", "").replace("©", "").strip()
    s = _VERSION_SUFFIX_RE.sub("", s).strip()
    # Turn dot/underscore-separated release names like "Sally.Face" or "Subnautica_Below_Zero" into spaces
    if "." in s and " " not in s:
        s = s.replace(".", " ")
    if "_" in s and " " not in s:
        s = s.replace("_", " ")
    if strip_editions:
        s = _EDITION_NOISE_RE.sub(" ", s).strip()
    return re.sub(r"\s+", " ", s).strip()


def _is_non_base_result(candidate_name: str, query_norm: str) -> bool:
    cand_norm = _norm_store_title(candidate_name)
    for kw in _NON_BASE_KEYWORDS:
        if kw in cand_norm.split() or f" {kw}" in f" {cand_norm}":
            if kw not in query_norm:
                return True
    return False


def _query_store_items(query_term: str, http: HttpFetcher) -> list[dict[str, Any]]:
    url = f"{_STORE_SEARCH_URL}?{urlencode({'term': query_term, 'l': 'english', 'cc': 'US'})}"
    resp = http.get(url)
    if resp.status != 200:
        raise AdapterError(f"Steam Store Search returned HTTP {resp.status}")
    data = parse_json_body(resp)
    raw_items = data.get("items") or []
    return [x for x in raw_items if isinstance(x, dict)] if isinstance(raw_items, list) else []


def search_steam_app_by_title(
    title: str,
    *,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> SteamStoreMatch | None:
    """Look up a game on Steam's public Store Search API (exact, edition-stripped, or high-confidence fuzzy).

    Strictly read-only and requires the ``steam`` plugin to be enabled so
    offline-first guarantees are never broken unexpectedly.
    """
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    want = _norm_store_title(title)
    want_core = _norm_store_title(title, strip_editions=True)
    if not want:
        return None
    http = fetcher or UrllibFetcher(frozenset({STEAM_STORE_HOST}))

    queries: list[str] = []
    q1 = _clean_search_term(title, strip_editions=False)
    q2 = _clean_search_term(title, strip_editions=True)
    if q1:
        queries.append(q1)
    if q2 and q2.casefold() != q1.casefold():
        queries.append(q2)
    # Also try stripping trailing " I" / " 1" if present (e.g., "Welcome to the Game I" -> "Welcome to the Game")
    q3 = re.sub(r"\s+(?:i|1)$", "", q2 or q1, flags=re.IGNORECASE).strip()
    if q3 and all(q3.casefold() != q.casefold() for q in queries):
        queries.append(q3)

    all_candidates: list[SteamStoreMatch] = []
    seen_ids: set[str] = set()

    def _collect(term: str) -> None:
        for entry in _query_store_items(term, http):
            if entry.get("type") not in (None, "app"):
                continue
            raw_id = entry.get("id")
            raw_name = entry.get("name")
            if raw_id is None or not isinstance(raw_name, str):
                continue
            aid = str(raw_id).strip()
            if not aid.isdigit() or aid in seen_ids:
                continue
            seen_ids.add(aid)
            all_candidates.append(SteamStoreMatch(app_id=aid, name=raw_name.strip()))

    def _pick_match() -> SteamStoreMatch | None:
        filtered = [c for c in all_candidates if not _is_non_base_result(c.name, want)]
        pool = filtered or all_candidates
        # Tier 1: Exact normalized title match
        for c in pool:
            if _norm_store_title(c.name) == want:
                return c
        # Tier 2: Core normalized title match (ignoring edition tags / trailing "I"/"1")
        want_no_one = re.sub(r"\s+(?:i|1)$", "", want_core).strip() or want_core
        for c in pool:
            cn = _norm_store_title(c.name, strip_editions=True)
            cn_no_one = re.sub(r"\s+(?:i|1)$", "", cn).strip() or cn
            if cn == want_core or (len(want_no_one) >= 5 and cn_no_one == want_no_one):
                return c
        # Tier 3: High-confidence fuzzy similarity (>= 0.86) to handle typos/contractions,
        # while strictly forbidding sequel number / Roman numeral mismatches.
        want_nums = _SEQUEL_TOKEN_RE.findall(want_core)
        best: tuple[float, SteamStoreMatch] | None = None
        for c in pool:
            cn = _norm_store_title(c.name, strip_editions=True)
            if not cn or len(want_core) < 5:
                continue
            if _SEQUEL_TOKEN_RE.findall(cn) != want_nums:
                continue
            ratio = difflib.SequenceMatcher(None, want_core, cn).ratio()
            if ratio >= 0.86 and (best is None or ratio > best[0]):
                best = (ratio, c)
        return best[1] if best is not None else None

    for term in queries:
        _collect(term)
        hit = _pick_match()
        if hit is not None:
            return hit
    return None


@dataclass(frozen=True)
class CatalogEnrichSummary:
    checked: int
    matched_appids: int
    schemas_synced: int
    definitions_imported: int
    unmatched: int


def fetch_steam_app_name(
    app_id: int | str,
    *,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> str | None:
    """Fetch a game's official Steam title by numeric AppID (keyless, public Store API)."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    aid = _validate_id(app_id, "app_id")
    http = fetcher or UrllibFetcher(frozenset({STEAM_STORE_HOST}))
    url = f"{_STORE_APPDETAILS_URL}?{urlencode({'appids': aid, 'filters': 'basic', 'l': 'english'})}"
    resp = http.get(url, timeout=10.0)
    if resp.status != 200:
        return None
    doc = parse_json_body(resp)
    entry = doc.get(aid)
    if not isinstance(entry, dict) or not entry.get("success"):
        return None
    inner = entry.get("data")
    if not isinstance(inner, dict):
        return None
    name = str(inner.get("name") or "").strip()
    return name or None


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

    from ..discovery import _read_local_steam_appid, looks_like_random_or_generic_folder
    from ..plugins import PluginDisabledError, load_enabled_plugins
    from ..registry import (
        RegistryError,
        add_alias,
        find_game,
        find_game_by_external_id,
        list_external_ids,
        list_games,
        rename_game,
        set_external_id,
    )
    from ..steam_local import LocalSteamError, read_local_steam_achievements
    from ..timeutil import utc_now
    from ..unlocks import record_imported_achievements

    clk = clock or utc_now
    do_search = search_fn or search_steam_app_by_title
    do_schema = schema_fn or fetch_steam_schema_only
    do_public = fetch_steam_public_catalog
    do_local = local_reader or read_local_steam_achievements

    games_by_id = {g.id: g for g in list_games(conn)}
    app_ids = {
        int(r[0])
        for r in conn.execute("SELECT id FROM games WHERE category = 'app' OR disable_auto_match = 1")
    }
    steam_enabled = "steam" in load_enabled_plugins(data_dir)
    matched_appids = 0
    schemas_synced = 0
    definitions_imported = 0
    unmatched = 0
    checked = 0
    online_lookups = 0

    for gid in dict.fromkeys(game_ids):
        game = games_by_id.get(gid)
        if game is None or gid in app_ids:
            continue
        checked += 1

        # Skip games that already have Steam achievement definitions
        existing_defs = int(
            conn.execute(
                "SELECT count(*) FROM achievements WHERE game_id = ? AND source = 'platform_import' AND lower(coalesce(platform, '')) = 'steam'",
                (gid,),
            ).fetchone()[0]
        )
        links = [e for e in list_external_ids(conn, game_id=gid) if e.platform == "steam"]
        appid = links[0].external_id if links else None

        # Step 0: Offline local steam_appid.txt check inside the game's registered install_dir / exe folder
        if not appid:
            for r_exec in conn.execute(
                "SELECT install_dir, exe_path FROM game_executables WHERE game_id = ? AND excluded = 0",
                (gid,),
            ):
                idir = Path(str(r_exec["install_dir"])) if r_exec["install_dir"] else None
                epath = Path(str(r_exec["exe_path"])) if r_exec["exe_path"] else None
                base_dir = idir or (epath.parent if epath else None)
                if base_dir is not None:
                    local_aid = _read_local_steam_appid(base_dir, epath)
                    if local_aid:
                        try:
                            set_external_id(conn, gid, "steam", local_aid, clock=clk)
                            appid = local_aid
                            matched_appids += 1
                        except RegistryError:
                            pass
                        break

        # Step 0.5: If the game's title looks like a random/generic folder name and we have a verified Steam AppID,
        # upgrade its display name to the official Steam title (keeping the old name as an alias).
        if appid and steam_enabled and looks_like_random_or_generic_folder(game.name):
            try:
                official_name = fetch_steam_app_name(appid, data_dir=data_dir)
            except (AdapterError, PluginDisabledError, OSError, ValueError):
                official_name = None
            if (
                official_name
                and official_name.casefold() != game.name.casefold()
                and find_game(conn, official_name) is None
            ):
                old_name = game.name
                try:
                    rename_game(conn, gid, official_name)
                    try:
                        add_alias(conn, gid, old_name)
                    except RegistryError:
                        pass
                except RegistryError:
                    pass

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
            existing_owner = find_game_by_external_id(conn, "steam", hit.app_id)
            if existing_owner is not None and existing_owner.id != gid:
                # Never hijack a Steam AppID that already belongs to another game entry
                unmatched += 1
                continue
            try:
                set_external_id(conn, gid, "steam", hit.app_id, clock=clk)
                appid = hit.app_id
                matched_appids += 1
            except RegistryError:
                unmatched += 1
                continue

        if appid and existing_defs == 0:
            items: list[ImportedAchievement] = []
            if api_key:
                try:
                    items = do_schema(api_key=api_key, app_id=appid, data_dir=data_dir)
                except (AdapterError, PluginDisabledError, OSError):
                    items = []
            if not items and schema_fn is None:
                try:
                    items = do_public(app_id=appid, data_dir=data_dir)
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


def fetch_owned_steam_games(
    api_key: str,
    steam_id: str,
    *,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]] | None:
    """Return owned/played Steam games (with appid, name, playtime_forever), or None if private/unavailable."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    if not api_key.strip() or not steam_id.strip():
        return None
    http = fetcher or UrllibFetcher(frozenset({STEAM_HOST}))
    q = urlencode(
        {
            "key": api_key.strip(),
            "steamid": steam_id.strip(),
            "include_appinfo": "1",
            "include_played_free_games": "1",
            "format": "json",
        }
    )
    try:
        resp = http.get(f"{_OWNED_GAMES_URL}?{q}", timeout=15.0)
    except AdapterError:
        return None
    if resp.status != 200:
        return None
    try:
        doc = parse_json_body(resp)
    except AdapterError:
        return None
    games = (doc.get("response") or {}).get("games")
    if not isinstance(games, list) or not games:
        return None
    out: list[dict[str, Any]] = []
    for g in games:
        if not isinstance(g, dict):
            continue
        aid = str(g.get("appid") or "").strip()
        if not aid.isdigit():
            continue
        name = str(g.get("name") or "").strip()
        raw_pt = g.get("playtime_forever", 0)
        try:
            pt_min = int(raw_pt) if raw_pt is not None and not isinstance(raw_pt, bool) else 0
        except (TypeError, ValueError):
            pt_min = 0
        out.append(
            {
                "appid": aid,
                "name": name,
                "playtime_forever": max(0, pt_min),
                "has_community_visible_stats": bool(g.get("has_community_visible_stats")),
            }
        )
    return out or None


def ensure_owned_steam_games_registered(
    conn,
    owned_games: list[dict[str, Any]],
    *,
    only_played: bool = True,
    clock=None,
) -> int:
    """Ensure played owned Steam games (including uninstalled ones) exist in SQLite and are Steam-linked.

    Returns the number of newly created game entries.
    """
    from ..discovery import is_non_game_app
    from ..registry import (
        RegistryError,
        add_game,
        find_game_by_external_id,
        find_game_loose,
        set_external_id,
    )
    from ..timeutil import utc_now

    clk = clock or utc_now
    created = 0
    for g in owned_games:
        aid = str(g.get("appid") or "").strip()
        name = str(g.get("name") or "").strip()
        pt_min = int(g.get("playtime_forever") or 0)
        if not aid.isdigit() or not name:
            continue
        if is_non_game_app(name, steam_appid=aid):
            continue
        existing = find_game_by_external_id(conn, "steam", aid)
        if existing is not None:
            continue
        loose = find_game_loose(conn, name)
        if loose is not None:
            try:
                set_external_id(conn, loose.id, "steam", aid, clock=clk)
            except RegistryError:
                pass
            continue
        if only_played and pt_min <= 0:
            continue
        try:
            gid = add_game(conn, name, clock=clk)
            set_external_id(conn, gid, "steam", aid, clock=clk)
            created += 1
        except RegistryError:
            continue
    return created


def fetch_owned_steam_appids(
    api_key: str,
    steam_id: str,
    *,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> set[str] | None:
    """Return the set of numeric Steam AppIDs owned/played by ``steam_id``, or None if private/unavailable."""
    owned = fetch_owned_steam_games(api_key, steam_id, data_dir=data_dir, fetcher=fetcher)
    if not owned:
        return None
    return {g["appid"] for g in owned}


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
    only_missing: bool = False,
    rarity_fn=None,
    max_workers: int = 8,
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
    if only_missing and links:
        missing_gids = {
            int(r[0])
            for r in conn.execute(
                """
                SELECT DISTINCT game_id FROM achievements
                WHERE game_id IS NOT NULL
                  AND source = 'platform_import'
                  AND lower(coalesce(platform, '')) = 'steam'
                  AND rarity_percent IS NULL
                """
            )
        }
        links = [e for e in links if e.game_id in missing_gids]
    if limit is not None:
        links = links[: max(0, limit)]
    if not links:
        return 0, 0

    def _fetch_one(link):
        try:
            return link, fetch_fn(link.external_id, data_dir=data_dir)
        except (AdapterError, ValueError):
            return link, {}

    if rarity_fn is None and len(links) > 1 and max_workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(links))) as pool:
            results = list(pool.map(_fetch_one, links))
    else:
        results = [_fetch_one(link) for link in links]

    games_updated = 0
    rows_updated = 0
    for link, pct_map in results:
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


def fetch_steam_game_achievements_v1(
    app_id: int | str,
    *,
    data_dir: Path,
    api_key: str | None = None,
    fetcher: HttpFetcher | None = None,
) -> dict[str, tuple[str, str | None, bool, float | None]]:
    """Fetch official Steam achievement titles, hidden descriptions, hidden flags, and rarity %.

    Unlike ``GetSchemaForGame/v2``, Valve's ``IPlayerService/GetGameAchievements/v1``
    returns ``localized_desc`` even for ``hidden: true`` achievements.
    Returns ``{internal_name: (localized_name, localized_desc, is_hidden, rarity_percent)}``.
    """
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    aid = _validate_id(app_id, "app_id")
    http = fetcher or UrllibFetcher(frozenset({STEAM_HOST}))
    q: dict[str, str] = {"appid": aid, "language": "english"}
    if api_key and api_key.strip():
        q["key"] = api_key.strip()
    url = f"{_GAME_ACHIEVEMENTS_V1_URL}?{urlencode(q)}"
    resp = http.get(url)
    if resp.status != 200:
        return {}
    try:
        data = parse_json_body(resp)
    except AdapterError:
        return {}
    items = (data.get("response") or {}).get("achievements") or []
    out: dict[str, tuple[str, str | None, bool, float | None]] = {}
    if isinstance(items, list):
        for entry in items:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("internal_name") or "").strip()
            if not key:
                continue
            name = str(entry.get("localized_name") or key).strip()
            raw_desc = entry.get("localized_desc")
            desc = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
            is_hidden = bool(entry.get("hidden"))
            pct: float | None = None
            raw_pct = entry.get("player_percent_unlocked")
            if raw_pct is not None and not isinstance(raw_pct, bool):
                try:
                    val = round(float(raw_pct), 2)
                    if 0.0 <= val <= 100.0:
                        pct = val
                except (TypeError, ValueError):
                    pct = None
            out[key] = (name, desc, is_hidden, pct)
    return out


def sync_steam_descriptions_and_hidden(
    conn,
    *,
    data_dir: Path,
    api_key: str | None = None,
    game_id: int | None = None,
    only_missing: bool = False,
    fetcher: HttpFetcher | None = None,
    max_workers: int = 8,
) -> tuple[int, int]:
    """Backfill hidden achievement descriptions & ``is_hidden`` flags for Steam games."""
    from ..db import transaction
    from ..registry import list_external_ids

    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    links = [
        e
        for e in list_external_ids(conn, game_id=game_id)
        if e.platform == "steam"
    ]
    if only_missing and links:
        missing_gids = {
            int(r[0])
            for r in conn.execute(
                """
                SELECT DISTINCT game_id FROM achievements
                WHERE game_id IS NOT NULL
                  AND source = 'platform_import'
                  AND lower(coalesce(platform, '')) = 'steam'
                  AND (description IS NULL OR trim(description) = '' OR rarity_percent IS NULL)
                """
            )
        }
        links = [e for e in links if e.game_id in missing_gids]
    if not links:
        return 0, 0

    shared_http = fetcher or UrllibFetcher(frozenset({STEAM_HOST}))

    def _fetch_one(link):
        try:
            meta = fetch_steam_game_achievements_v1(
                link.external_id, data_dir=data_dir, api_key=api_key, fetcher=shared_http
            )
        except (AdapterError, ValueError):
            meta = {}
        return link.game_id, meta

    use_pool = fetcher is None and len(links) > 1 and max_workers > 1
    if use_pool:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(links))) as pool:
            results = list(pool.map(_fetch_one, links))
    else:
        results = [_fetch_one(link) for link in links]

    games_updated: set[int] = set()
    rows_updated = 0
    with transaction(conn):
        for gid, meta in results:
            if not meta:
                continue
            changed_game = 0
            for apiname, (_name, desc, is_hidden, pct) in meta.items():
                cur = conn.execute(
                    """
                    UPDATE achievements
                    SET description = CASE
                            WHEN (description IS NULL OR trim(description) = '') AND ? IS NOT NULL THEN ?
                            ELSE description
                        END,
                        is_hidden = CASE WHEN ? = 1 THEN 1 ELSE is_hidden END,
                        rarity_percent = COALESCE(rarity_percent, ?)
                    WHERE game_id = ? AND source = 'platform_import'
                      AND lower(coalesce(platform, '')) = 'steam' AND key = ?
                      AND (
                            ((description IS NULL OR trim(description) = '') AND ? IS NOT NULL)
                         OR (? = 1 AND is_hidden = 0)
                         OR (rarity_percent IS NULL AND ? IS NOT NULL)
                      )
                    """,
                    (desc, desc, int(is_hidden), pct, gid, apiname, desc, int(is_hidden), pct),
                )
                changed_game += cur.rowcount
            if changed_game > 0:
                games_updated.add(gid)
                rows_updated += changed_game
    return len(games_updated), rows_updated


_STEAM_ACH_ICON_BASE = "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps"


def fetch_steam_public_catalog(
    *,
    app_id: int | str,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> list[ImportedAchievement]:
    """Fetch a game's full Steam achievement list with ZERO API key and ZERO Steam login.

    Uses Valve's public ``IPlayerService/GetGameAchievements/v1`` endpoint,
    returning keys, titles, descriptions (including hidden descriptions),
    hidden flags, global unlock %, and official icon URLs.
    """
    require_plugin_enabled(
        BUILTIN_MANIFESTS["steam"],
        data_dir=data_dir,
        required_permission="network:steam",
    )
    aid = _validate_id(app_id, "app_id")
    http = fetcher or UrllibFetcher(frozenset({STEAM_HOST}))
    url = f"{_GAME_ACHIEVEMENTS_V1_URL}?{urlencode({'appid': aid, 'language': 'english'})}"
    resp = http.get(url)
    if resp.status != 200:
        raise AdapterError(f"Steam public catalog returned HTTP {resp.status}")
    data = parse_json_body(resp)
    raw_items = (data.get("response") or {}).get("achievements") or []
    if not isinstance(raw_items, list):
        return []
    out: list[ImportedAchievement] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("internal_name") or "").strip()
        if not key:
            continue
        title = str(entry.get("localized_name") or key).strip() or key
        raw_desc = entry.get("localized_desc")
        desc = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
        is_hidden = bool(entry.get("hidden"))
        pct: float | None = None
        raw_pct = entry.get("player_percent_unlocked")
        if raw_pct is not None and not isinstance(raw_pct, bool):
            try:
                val = round(float(raw_pct), 2)
                if 0.0 <= val <= 100.0:
                    pct = val
            except (TypeError, ValueError):
                pct = None
        raw_icon = str(entry.get("icon") or "").strip()
        raw_gray = str(entry.get("icon_gray") or "").strip()
        icon_url = (
            raw_icon
            if raw_icon.startswith("https://")
            else (f"{_STEAM_ACH_ICON_BASE}/{aid}/{raw_icon}" if raw_icon and "/" not in raw_icon else None)
        )
        locked_url = (
            raw_gray
            if raw_gray.startswith("https://")
            else (f"{_STEAM_ACH_ICON_BASE}/{aid}/{raw_gray}" if raw_gray and "/" not in raw_gray else None)
        )
        out.append(
            ImportedAchievement(
                key=key,
                title=title,
                description=desc,
                achieved=False,
                unlocked_at=None,
                payload={"app_id": aid, "public_catalog": True},
                platform="steam",
                icon_url=icon_url,
                icon_locked_url=locked_url,
                is_hidden=is_hidden,
                rarity_percent=pct,
            )
        )
    return out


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
    # Supplement missing hidden descriptions via Valve's GetGameAchievements/v1 when needed
    v1_map: dict[str, tuple[str, str | None, bool, float | None]] = {}
    if any(desc is None for (_t, desc, _i, _ig, _h) in schema_map.values()):
        try:
            v1_map = fetch_steam_game_achievements_v1(
                aid, data_dir=data_dir, api_key=api_key, fetcher=http
            )
        except AdapterError:
            v1_map = {}
    try:
        rarity_map = fetch_steam_global_rarity(aid, data_dir=data_dir, fetcher=http)
    except AdapterError:
        rarity_map = {}
    return [
        ImportedAchievement(
            key=key,
            title=title,
            description=desc or (v1_map[key][1] if key in v1_map else None),
            achieved=False,
            unlocked_at=None,
            payload={"steam_appid": int(aid)},
            platform="steam",
            icon_url=icon,
            icon_locked_url=icongray,
            is_hidden=bool(is_hidden or (v1_map[key][2] if key in v1_map else False)),
            rarity_percent=rarity_map.get(key)
            if rarity_map.get(key) is not None
            else (v1_map[key][3] if key in v1_map else None),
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
    v1_map: dict[str, tuple[str, str | None, bool, float | None]] = {}
    if any(desc is None for (_t, desc, _i, _ig, _h) in schema_map.values()):
        try:
            v1_map = fetch_steam_game_achievements_v1(
                aid, data_dir=data_dir, api_key=api_key, fetcher=http
            )
        except AdapterError:
            v1_map = {}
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
        v1_entry = v1_map.get(apiname)
        description = (
            str(desc).strip()
            if isinstance(desc, str) and desc.strip()
            else (schema_desc or (v1_entry[1] if v1_entry else None))
        )
        effective_hidden = bool(is_hidden or (v1_entry[2] if v1_entry else False))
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
                is_hidden=effective_hidden,
                rarity_percent=rarity_map.get(apiname)
                if rarity_map.get(apiname) is not None
                else (v1_entry[3] if v1_entry else None),
            )
        )
    return imported


@dataclass(frozen=True)
class SteamLivePresence:
    title_name: str
    app_id: str | None = None


def fetch_steam_live_presence(
    *,
    api_key: str,
    steam_id: str,
    fetcher: HttpFetcher | None = None,
    data_dir: Path | None = None,
) -> SteamLivePresence | None:
    """Return the game currently being played on Steam (e.g. Steam Deck / another PC), if public."""
    if data_dir is not None:
        require_plugin_enabled(
            BUILTIN_MANIFESTS["steam"], data_dir=data_dir, required_permission="network:steam"
        )
    if not api_key.strip() or not steam_id.strip():
        return None
    http = fetcher or UrllibFetcher(allowed_hosts=frozenset({STEAM_HOST}))
    url = f"{_PLAYER_SUMMARIES_URL}?{urlencode({'key': api_key.strip(), 'steamids': steam_id.strip()})}"
    resp = http.get(url, timeout=10.0)
    if resp.status != 200:
        return None
    doc = parse_json_body(resp.body)
    players = (doc.get("response") or {}).get("players") or []
    if not isinstance(players, list) or not players:
        return None
    p = players[0] if isinstance(players[0], dict) else {}
    title = str(p.get("gameextrainfo") or "").strip()
    if not title:
        return None
    gid = str(p.get("gameid") or "").strip() or None
    return SteamLivePresence(title_name=title, app_id=gid)
