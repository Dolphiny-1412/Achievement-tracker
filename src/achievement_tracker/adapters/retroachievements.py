"""Read-only RetroAchievements Web API adapter (Layer 3, disabled by default).

Uses ``API_GetGameInfoAndUserProgress.php`` with a user-supplied RetroAchievements
Web API key (``RA_API_KEY`` or Windows Credential Manager). Strictly read-only.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from ..plugins import BUILTIN_MANIFESTS, ImportedAchievement, require_plugin_enabled
from ..registry import add_game, find_game_by_external_id, find_game_loose, set_external_id
from ..timeutil import Clock, utc_now
from ..unlocks import record_imported_achievements, sync_derived_platinums
from . import AdapterError, HttpFetcher, UrllibFetcher, parse_json_body

RA_HOST = "retroachievements.org"
_PROGRESS_URL = f"https://{RA_HOST}/API/API_GetGameInfoAndUserProgress.php"
_RECENT_GAMES_URL = f"https://{RA_HOST}/API/API_GetUserRecentlyPlayedGames.php"


@dataclass(frozen=True)
class RetroAchievementsSyncSummary:
    username: str
    games_synced: int
    games_created: int
    definitions_seen: int
    newly_unlocked: int
    already_unlocked: int


def _parse_ra_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _pick(obj: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in obj and obj[k] is not None:
            return obj[k]
    return None


def fetch_retroachievements(
    *,
    api_key: str,
    username: str,
    ra_game_id: int | str,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> list[ImportedAchievement]:
    """Fetch read-only RetroAchievements progress for one user + RA game ID."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["retroachievements"],
        data_dir=data_dir,
        required_permission="network:retroachievements",
    )
    if not api_key or not api_key.strip():
        raise AdapterError("RetroAchievements API key is missing (set RA_API_KEY or save via secret set)")
    user = username.strip()
    if not user:
        raise ValueError("RetroAchievements username must not be empty")
    gid = str(ra_game_id).strip()
    if not gid.isdigit():
        raise ValueError(f"ra_game_id must be numeric, got {ra_game_id!r}")

    http = fetcher or UrllibFetcher(frozenset({RA_HOST}))
    url = f"{_PROGRESS_URL}?{urlencode({'u': user, 'g': gid, 'y': api_key.strip()})}"
    resp = http.get(url)
    if resp.status in (401, 403):
        raise AdapterError(f"RetroAchievements rejected credentials (HTTP {resp.status})")
    if resp.status != 200:
        raise AdapterError(f"RetroAchievements returned HTTP {resp.status}")

    data = parse_json_body(resp)
    raw_ach = _pick(data, "Achievements", "achievements")
    if not isinstance(raw_ach, dict):
        return []

    imported: list[ImportedAchievement] = []
    for fallback_id, entry in raw_ach.items():
        if not isinstance(entry, dict):
            continue
        ach_id = str(_pick(entry, "ID", "id") or fallback_id).strip()
        if not ach_id:
            continue
        title = str(_pick(entry, "Title", "title") or f"Achievement {ach_id}").strip()
        raw_desc = _pick(entry, "Description", "description")
        desc = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
        hardcore_raw = _pick(entry, "DateEarnedHardcore", "dateEarnedHardcore")
        softcore_raw = _pick(entry, "DateEarned", "dateEarned")
        earned_ts = _parse_ra_timestamp(hardcore_raw) or _parse_ra_timestamp(softcore_raw)
        achieved = earned_ts is not None
        points = _pick(entry, "Points", "points")
        badge = _pick(entry, "BadgeName", "badgeName")
        icon_url = f"https://media.retroachievements.org/Badge/{badge}.png" if isinstance(badge, str) and badge.strip() else None
        icon_locked_url = f"https://media.retroachievements.org/Badge/{badge}_lock.png" if icon_url else None
        imported.append(
            ImportedAchievement(
                key=f"ra_{ach_id}",
                title=title,
                description=desc,
                achieved=achieved,
                unlocked_at=earned_ts,
                payload={
                    "ra_game_id": int(gid),
                    "ra_achievement_id": ach_id,
                    "hardcore": bool(hardcore_raw),
                    **({"points": int(points)} if isinstance(points, int) else {}),
                },
                platform="retroachievements",
                icon_url=icon_url,
                icon_locked_url=icon_locked_url,
            )
        )
    return imported


def fetch_ra_recent_games(
    *,
    api_key: str,
    username: str,
    data_dir: Path,
    count: int = 25,
    fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]]:
    """Fetch a user's recently played RetroAchievements games (read-only)."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["retroachievements"],
        data_dir=data_dir,
        required_permission="network:retroachievements",
    )
    if not api_key or not api_key.strip():
        raise AdapterError("RetroAchievements API key is missing")
    user = username.strip()
    if not user:
        raise ValueError("RetroAchievements username must not be empty")
    http = fetcher or UrllibFetcher(frozenset({RA_HOST}))
    url = f"{_RECENT_GAMES_URL}?{urlencode({'u': user, 'c': max(1, min(50, int(count))), 'y': api_key.strip()})}"
    resp = http.get(url)
    if resp.status in (401, 403):
        raise AdapterError(f"RetroAchievements rejected credentials (HTTP {resp.status})")
    if resp.status != 200:
        raise AdapterError(f"RetroAchievements returned HTTP {resp.status}")
    try:
        raw = json.loads(resp.body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise AdapterError(f"unexpected non-JSON response from RetroAchievements (HTTP {resp.status})") from exc
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        gid = _pick(item, "GameID", "gameId", "id")
        title = str(_pick(item, "Title", "title") or "").strip()
        if gid is None or not str(gid).isdigit() or not title:
            continue
        console = str(_pick(item, "ConsoleName", "consoleName") or "").strip()
        out.append({"ra_game_id": str(gid), "title": title, "console": console})
    return out


def sync_retroachievements_account(
    conn: sqlite3.Connection,
    *,
    api_key: str,
    username: str,
    data_dir: Path,
    count: int = 25,
    fetcher: HttpFetcher | None = None,
    clock: Clock = utc_now,
) -> RetroAchievementsSyncSummary:
    """Sync recently played RetroAchievements games & unlocks into SQLite."""
    user = username.strip()
    recent = fetch_ra_recent_games(
        api_key=api_key,
        username=user,
        data_dir=data_dir,
        count=count,
        fetcher=fetcher,
    )
    games_synced = games_created = defs_seen = newly = already = 0
    for entry in recent:
        ra_gid = entry["ra_game_id"]
        title = entry["title"]
        items = fetch_retroachievements(
            api_key=api_key,
            username=user,
            ra_game_id=ra_gid,
            data_dir=data_dir,
            fetcher=fetcher,
        )
        if not items:
            continue
        existing = find_game_by_external_id(conn, "retroachievements", ra_gid)
        if existing is None:
            existing = find_game_loose(conn, title)
        if existing is None:
            gid = add_game(conn, title, clock=clock)
            games_created += 1
        else:
            gid = existing.id
        set_external_id(conn, gid, "retroachievements", ra_gid, clock=clock)
        summary = record_imported_achievements(
            conn,
            game_id=gid,
            items=items,
            source="emulator",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="retroachievements",
            clock=clock,
        )
        games_synced += 1
        defs_seen += summary.definitions_seen
        newly += summary.newly_unlocked
        already += summary.already_unlocked
    if newly > 0:
        sync_derived_platinums(conn, clock=clock)
    return RetroAchievementsSyncSummary(
        username=user,
        games_synced=games_synced,
        games_created=games_created,
        definitions_seen=defs_seen,
        newly_unlocked=newly,
        already_unlocked=already,
    )
