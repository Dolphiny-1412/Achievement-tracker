"""Read-only RetroAchievements Web API adapter (Layer 3, disabled by default).

Uses ``API_GetGameInfoAndUserProgress.php`` with a user-supplied RetroAchievements
Web API key (``RA_API_KEY`` or Windows Credential Manager). Strictly read-only.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from ..plugins import BUILTIN_MANIFESTS, ImportedAchievement, require_plugin_enabled
from . import AdapterError, HttpFetcher, UrllibFetcher, parse_json_body

RA_HOST = "retroachievements.org"
_PROGRESS_URL = f"https://{RA_HOST}/API/API_GetGameInfoAndUserProgress.php"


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
