"""Cross-platform playtime sync (PSN + Steam offline/online + manual external platforms).

Stores per-platform playtime in ``game_platform_playtime`` and combines it
cleanly with local PC sessions without double-counting Steam PC sessions.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlencode

from .adapters import AdapterError, HttpFetcher, UrllibFetcher
from .adapters.psn import (
    PsnTransport,
    UrllibPsnTransport,
    _json_obj,
    exchange_npsso_for_access_token,
)
from .db import transaction
from .discovery import find_local_steam_id, find_steam_root, is_non_game_app
from .plugins import BUILTIN_MANIFESTS, require_plugin_enabled
from .registry import find_game_by_external_id, find_game_loose
from .steam_local import steamid64_to_account_id
from .timeutil import Clock, to_iso, utc_now

_PSN_GAMELIST_URL = "https://m.np.playstation.com/api/gamelist/v2/users/me/titles"
_STEAM_OWNED_GAMES_URL = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
_STEAM_API_HOSTS = frozenset({"api.steampowered.com"})

_ISO_DUR_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$",
    re.I,
)
_VDF_APP_PLAYTIME_RE = re.compile(r'"(\d+)"\s*\{\s*[^}]*?"Playtime"\s*"(\d+)"', re.S | re.I)

VALID_PLAYTIME_PLATFORMS = frozenset({"psn", "steam", "epic", "xbox", "gog", "switch", "other"})
_PC_LAUNCHER_PLATFORMS = frozenset({"steam", "epic", "gog"})


@dataclass(frozen=True)
class PlaytimeSyncSummary:
    platform: str
    games_updated: int
    total_hours_synced: float


def parse_iso8601_duration(text: str | None) -> float:
    """Convert an ISO-8601 duration string (e.g. ``'PT648H3M40S'``) to seconds."""
    if not text or not isinstance(text, str):
        return 0.0
    m = _ISO_DUR_RE.match(text.strip())
    if not m:
        return 0.0
    days = float(m.group("days") or 0)
    hours = float(m.group("hours") or 0)
    minutes = float(m.group("minutes") or 0)
    seconds = float(m.group("seconds") or 0)
    return days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds


def combine_game_playtime(
    local_pc_seconds: float,
    platform_playtime: Mapping[str, float],
    *,
    combine: bool = True,
) -> tuple[float, dict[str, float]]:
    """Combine local PC sessions with synced external platform playtimes without double-counting.

    Rules:
    - If ``combine=False``, returns only local PC session playtime.
    - Console/separate platforms (``psn``, ``xbox``, ``switch``, ``other``) add directly.
    - PC launcher totals (``steam``, ``epic``, ``gog``) are reconciled against local PC
      sessions using ``max(local_pc_seconds, sum(pc_launchers))`` so lifetime Steam/Epic
      hours don't double-count local PC sessions while still counting every live second.
    """
    local = max(0.0, float(local_pc_seconds or 0.0))
    if not combine or not platform_playtime:
        bd = {"pc": round(local, 1)} if local > 0 else {}
        return round(local, 3), bd

    breakdown: dict[str, float] = {}
    pc_launcher_sum = 0.0
    separate_sum = 0.0
    for raw_plat, raw_sec in platform_playtime.items():
        sec = max(0.0, float(raw_sec or 0.0))
        if sec <= 0:
            continue
        p = str(raw_plat).strip().lower()
        breakdown[p] = round(sec, 1)
        if p in _PC_LAUNCHER_PLATFORMS:
            pc_launcher_sum += sec
        else:
            separate_sum += sec

    if local > 0:
        breakdown["pc_local"] = round(local, 1)

    total = max(local, pc_launcher_sum) + separate_sum
    return round(total, 3), breakdown


def set_game_platform_playtime(
    conn: sqlite3.Connection,
    game_id: int,
    platform: str,
    playtime_seconds: float,
    *,
    clock: Clock = utc_now,
) -> None:
    """Upsert or clear a game's synced playtime for one external platform."""
    plat = platform.strip().lower()
    if plat not in VALID_PLAYTIME_PLATFORMS:
        raise ValueError(f"platform must be one of {sorted(VALID_PLAYTIME_PLATFORMS)}")
    sec = float(playtime_seconds)
    if sec < 0:
        raise ValueError("playtime_seconds must be >= 0")
    now_iso = to_iso(clock())
    with transaction(conn):
        if sec == 0:
            conn.execute(
                "DELETE FROM game_platform_playtime WHERE game_id = ? AND platform = ?",
                (game_id, plat),
            )
        else:
            conn.execute(
                """
                INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(game_id, platform) DO UPDATE SET
                    playtime_seconds = excluded.playtime_seconds,
                    synced_at = excluded.synced_at
                """,
                (game_id, plat, sec, now_iso),
            )


def load_all_platform_playtime(conn: sqlite3.Connection) -> dict[int, dict[str, float]]:
    """Return ``{game_id: {platform: playtime_seconds}}`` for all games."""
    out: dict[int, dict[str, float]] = {}
    for row in conn.execute(
        "SELECT game_id, lower(platform) AS plat, playtime_seconds FROM game_platform_playtime"
    ):
        sec = float(row["playtime_seconds"] or 0.0)
        if sec > 0:
            out.setdefault(int(row["game_id"]), {})[str(row["plat"])] = sec
    return out


def sync_psn_playtime(
    conn: sqlite3.Connection,
    *,
    npsso: str,
    data_dir: Path,
    transport: PsnTransport | None = None,
    clock: Clock = utc_now,
) -> PlaytimeSyncSummary:
    """Sync exact PS4/PS5 playtime (``playDuration``) from Sony's Game List v2 API."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)
    hdrs = {"Authorization": f"Bearer {token}", "Accept-Language": "en-US"}

    totals_by_gid: dict[int, float] = {}
    offset = 0
    limit = 200
    for _ in range(15):  # safety page cap (3000 titles)
        url = f"{_PSN_GAMELIST_URL}?limit={limit}&offset={offset}"
        resp = http.request("GET", url, headers=hdrs)
        if resp.status in (401, 403):
            raise AdapterError("PSN token rejected when reading playtime (HTTP 401/403)")
        if resp.status != 200:
            raise AdapterError(f"PSN Game List API returned HTTP {resp.status}")
        doc = _json_obj(resp)
        titles = doc.get("titles") or []
        if not isinstance(titles, list) or not titles:
            break
        for item in titles:
            if not isinstance(item, dict):
                continue
            cat = str(item.get("category") or "").lower()
            if "app" in cat or "media" in cat:
                continue
            name = str(item.get("name") or "").strip()
            if not name or is_non_game_app(name):
                continue
            sec = parse_iso8601_duration(item.get("playDuration"))
            if sec <= 0:
                continue
            game = find_game_loose(conn, name)
            if game is None:
                continue
            # Sum PS4 + PS5 editions of the same unified game (e.g. Fortnite PS5 + PS4)
            totals_by_gid[game.id] = totals_by_gid.get(game.id, 0.0) + sec
        next_off = doc.get("nextOffset")
        if next_off is None or int(next_off) <= offset:
            break
        offset = int(next_off)

    now_iso = to_iso(clock())
    if totals_by_gid:
        with transaction(conn):
            conn.executemany(
                """
                INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at)
                VALUES (?, 'psn', ?, ?)
                ON CONFLICT(game_id, platform) DO UPDATE SET
                    playtime_seconds = excluded.playtime_seconds,
                    synced_at = excluded.synced_at
                """,
                [(gid, round(sec, 1), now_iso) for gid, sec in totals_by_gid.items()],
            )

    return PlaytimeSyncSummary(
        platform="psn",
        games_updated=len(totals_by_gid),
        total_hours_synced=round(sum(totals_by_gid.values()) / 3600.0, 2),
    )


def read_local_steam_playtime_minutes(
    *,
    steam_root: Path | None = None,
    steam_id: str | None = None,
) -> dict[str, int]:
    """Read offline Steam playtime (minutes) per AppID from ``<Steam>/userdata/*/config/localconfig.vdf``."""
    root = steam_root or find_steam_root()
    if root is None:
        return {}
    ud = root / "userdata"
    if not ud.is_dir():
        return {}

    target_acct = None
    sid = steam_id or find_local_steam_id(root)
    if sid:
        try:
            target_acct = steamid64_to_account_id(sid)
        except Exception:
            target_acct = None

    cfg_files: list[Path] = []
    if target_acct:
        preferred = ud / target_acct / "config" / "localconfig.vdf"
        if preferred.is_file():
            cfg_files.append(preferred)
    if not cfg_files:
        cfg_files = sorted(ud.glob("*/config/localconfig.vdf"))

    playtime_mins: dict[str, int] = {}
    for cfg in cfg_files:
        try:
            text = cfg.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for app_id, raw_min in _VDF_APP_PLAYTIME_RE.findall(text):
            mins = int(raw_min)
            if mins > playtime_mins.get(app_id, 0):
                playtime_mins[app_id] = mins
    return playtime_mins


def sync_steam_playtime(
    conn: sqlite3.Connection,
    *,
    api_key: str | None = None,
    steam_id: str | None = None,
    data_dir: Path | None = None,
    steam_root: Path | None = None,
    fetcher: HttpFetcher | None = None,
    clock: Clock = utc_now,
) -> PlaytimeSyncSummary:
    """Sync Steam playtime (offline ``localconfig.vdf`` + optional ``GetOwnedGames`` Web API)."""
    mins_by_appid = read_local_steam_playtime_minutes(steam_root=steam_root, steam_id=steam_id)

    # Online enrichment via IPlayerService/GetOwnedGames/v1 when steam plugin + key + steamid are available
    sid = steam_id or find_local_steam_id(steam_root)
    if api_key and sid and data_dir is not None:
        try:
            require_plugin_enabled(
                BUILTIN_MANIFESTS["steam"],
                data_dir=data_dir,
                required_permission="network:steam",
            )
            http = fetcher or UrllibFetcher(_STEAM_API_HOSTS)
            q = urlencode(
                {
                    "key": api_key.strip(),
                    "steamid": sid.strip(),
                    "include_played_free_games": "1",
                    "format": "json",
                }
            )
            resp = http.get(f"{_STEAM_OWNED_GAMES_URL}?{q}", timeout=15.0)
            if resp.status == 200:
                doc = json.loads(resp.body.decode("utf-8"))
                for g in (doc.get("response") or {}).get("games") or []:
                    if not isinstance(g, dict):
                        continue
                    aid = str(g.get("appid") or "")
                    pm = int(g.get("playtime_forever") or 0)
                    if aid.isdigit() and pm > mins_by_appid.get(aid, 0):
                        mins_by_appid[aid] = pm
        except Exception:
            # Offline localconfig.vdf values still succeed cleanly!
            pass

    totals_by_gid: dict[int, float] = {}
    for aid, mins in mins_by_appid.items():
        if mins <= 0:
            continue
        game = find_game_by_external_id(conn, "steam", aid)
        if game is None:
            continue
        sec = float(mins) * 60.0
        if sec > totals_by_gid.get(game.id, 0.0):
            totals_by_gid[game.id] = sec

    now_iso = to_iso(clock())
    if totals_by_gid:
        with transaction(conn):
            conn.executemany(
                """
                INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at)
                VALUES (?, 'steam', ?, ?)
                ON CONFLICT(game_id, platform) DO UPDATE SET
                    playtime_seconds = excluded.playtime_seconds,
                    synced_at = excluded.synced_at
                """,
                [(gid, round(sec, 1), now_iso) for gid, sec in totals_by_gid.items()],
            )

    return PlaytimeSyncSummary(
        platform="steam",
        games_updated=len(totals_by_gid),
        total_hours_synced=round(sum(totals_by_gid.values()) / 3600.0, 2),
    )
