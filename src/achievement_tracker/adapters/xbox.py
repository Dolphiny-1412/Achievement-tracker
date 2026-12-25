"""Read-only Xbox / PC Game Pass achievement adapter (Layer 3, disabled by default).

Uses the OpenXBL REST API (``https://xbl.io/api/v2``) with a user-supplied
read-only API key (``XBOX_API_KEY`` or Windows Credential Manager). Zero Xbox
passwords are ever touched or stored, and the tracker is strictly read-only.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from ..plugins import BUILTIN_MANIFESTS, ImportedAchievement, require_plugin_enabled
from ..registry import (
    add_game,
    find_game_by_external_id,
    find_game_loose,
    set_external_id,
)
from ..timeutil import Clock, utc_now
from ..unlocks import record_imported_achievements, sync_derived_platinums
from . import AdapterError, HttpFetcher, UrllibFetcher, parse_json_body

XBOX_HOST = "xbl.io"
_XBOX_BASE = f"https://{XBOX_HOST}/api/v2"
_MAX_TITLE_PAGES = 5


@dataclass(frozen=True)
class XboxTitle:
    title_id: str
    name: str
    display_image: str | None = None
    devices: tuple[str, ...] = ()
    current_achievements: int = 0
    total_achievements: int = 0
    current_gamerscore: int = 0
    total_gamerscore: int = 0


@dataclass(frozen=True)
class XboxSyncSummary:
    gamertag: str | None
    xuid: str | None
    titles_seen: int
    titles_synced: int
    games_created: int
    definitions_seen: int
    newly_unlocked: int
    already_unlocked: int
    skipped_errors: int = 0


def _make_fetcher(api_key: str, fetcher: HttpFetcher | None) -> HttpFetcher:
    if fetcher is not None:
        return fetcher
    return UrllibFetcher(
        frozenset({XBOX_HOST}),
        extra_headers={
            "X-Authorization": api_key.strip(),
            "Accept": "application/json",
            "Accept-Language": "en-US",
        },
    )


def _normalize_icon_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith("http://") and ".xboxlive.com" in s.lower():
        s = "https://" + s[len("http://") :]
    if s.startswith("https://"):
        return s
    return None


def _parse_xbox_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Truncate >6 fractional second digits (Xbox Live sends 7-digit ticks)
    if "." in text:
        head, tail = text.split(".", 1)
        tz_idx = -1
        for sep in ("+", "-"):
            idx = tail.find(sep)
            if idx != -1:
                tz_idx = idx
                break
        if tz_idx != -1:
            frac = tail[:tz_idx][:6]
            tz = tail[tz_idx:]
            text = f"{head}.{frac}{tz}"
        else:
            text = f"{head}.{tail[:6]}"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    # Xbox returns 0001-01-01T00:00:00Z for unearned achievements
    if dt.year < 2000:
        return None
    return dt


def _extract_gamertag_from_account(doc: dict[str, Any]) -> tuple[str | None, str | None]:
    users = doc.get("profileUsers")
    if isinstance(users, list) and users:
        first = users[0] if isinstance(users[0], dict) else {}
        xuid = str(first.get("id") or "").strip() or None
        settings = first.get("settings")
        gamertag: str | None = None
        modern: str | None = None
        if isinstance(settings, list):
            for entry in settings:
                if not isinstance(entry, dict):
                    continue
                sid = str(entry.get("id") or "")
                val = str(entry.get("value") or "").strip()
                if not val:
                    continue
                if sid == "ModernGamertag":
                    modern = val
                elif sid in ("Gamertag", "GameDisplayName") and not gamertag:
                    gamertag = val
        return (xuid, modern or gamertag)
    # Fallback flat response
    xuid = str(doc.get("xuid") or doc.get("id") or "").strip() or None
    gt = str(doc.get("gamertag") or doc.get("ModernGamertag") or "").strip() or None
    return (xuid, gt)


def fetch_xbox_account(
    *,
    api_key: str,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> tuple[str | None, str | None]:
    """Fetch the signed-in Xbox XUID and Gamertag (read-only)."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["xbox"],
        data_dir=data_dir,
        required_permission="network:xbox",
    )
    if not api_key or not api_key.strip():
        raise AdapterError("Xbox OpenXBL API key is missing (save xbox_api_key first)")

    http = _make_fetcher(api_key, fetcher)
    resp = http.get(f"{_XBOX_BASE}/account")
    if resp.status in (401, 403):
        raise AdapterError(f"OpenXBL rejected API key (HTTP {resp.status}) — check your key at xbl.io")
    if resp.status != 200:
        raise AdapterError(f"OpenXBL account lookup returned HTTP {resp.status}")
    return _extract_gamertag_from_account(parse_json_body(resp))


def fetch_xbox_titles(
    *,
    api_key: str,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> list[XboxTitle]:
    """Fetch played Xbox / PC Game Pass titles with achievement summaries."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["xbox"],
        data_dir=data_dir,
        required_permission="network:xbox",
    )
    if not api_key or not api_key.strip():
        raise AdapterError("Xbox OpenXBL API key is missing (save xbox_api_key first)")

    http = _make_fetcher(api_key, fetcher)
    titles: list[XboxTitle] = []
    seen_ids: set[str] = set()
    token: str | None = None

    for _ in range(_MAX_TITLE_PAGES):
        url = f"{_XBOX_BASE}/achievements"
        if token:
            url = f"{url}?{urlencode({'continuationToken': token})}"
        resp = http.get(url)
        if resp.status in (401, 403):
            raise AdapterError(f"OpenXBL rejected API key (HTTP {resp.status})")
        if resp.status != 200:
            raise AdapterError(f"OpenXBL titles list returned HTTP {resp.status}")
        doc = parse_json_body(resp)
        raw_titles = doc.get("titles") or []
        if not isinstance(raw_titles, list):
            break
        for entry in raw_titles:
            if not isinstance(entry, dict):
                continue
            tid = str(entry.get("titleId") or "").strip()
            name = str(entry.get("name") or "").strip()
            if not tid or not name or tid in seen_ids:
                continue
            seen_ids.add(tid)
            ach = entry.get("achievement") if isinstance(entry.get("achievement"), dict) else {}
            raw_devs = entry.get("devices") if isinstance(entry.get("devices"), list) else []
            devs = tuple(str(d).strip() for d in raw_devs if d)
            titles.append(
                XboxTitle(
                    title_id=tid,
                    name=name,
                    display_image=_normalize_icon_url(entry.get("displayImage")),
                    devices=devs,
                    current_achievements=int(ach.get("currentAchievements") or 0),
                    total_achievements=int(ach.get("totalAchievements") or 0),
                    current_gamerscore=int(ach.get("currentGamerscore") or 0),
                    total_gamerscore=int(ach.get("totalGamerscore") or 0),
                )
            )
        paging = doc.get("pagingInfo") if isinstance(doc.get("pagingInfo"), dict) else {}
        next_tok = paging.get("continuationToken")
        if not next_tok or not isinstance(next_tok, str):
            break
        token = next_tok
    return titles


def fetch_xbox_title_achievements(
    *,
    api_key: str,
    title_id: str | int,
    data_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> list[ImportedAchievement]:
    """Fetch all achievement definitions and unlock states for one Xbox title."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["xbox"],
        data_dir=data_dir,
        required_permission="network:xbox",
    )
    if not api_key or not api_key.strip():
        raise AdapterError("Xbox OpenXBL API key is missing")
    tid = str(title_id).strip()
    if not tid:
        raise ValueError("title_id must not be empty")

    http = _make_fetcher(api_key, fetcher)
    url = f"{_XBOX_BASE}/achievements/title/{quote(tid, safe='')}"
    resp = http.get(url)
    if resp.status in (401, 403):
        raise AdapterError(f"OpenXBL rejected API key (HTTP {resp.status})")
    if resp.status != 200:
        raise AdapterError(f"OpenXBL title {tid} returned HTTP {resp.status}")

    doc = parse_json_body(resp)
    raw_list = doc.get("achievements") or []
    if not isinstance(raw_list, list):
        return []

    items: list[ImportedAchievement] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        aid = str(entry.get("id") or "").strip()
        if not aid:
            continue
        title = str(entry.get("name") or f"Achievement #{aid}").strip()
        state = str(entry.get("progressState") or "").strip().lower()
        achieved = state == "achieved"
        is_secret = bool(entry.get("isSecret"))

        desc_raw = entry.get("description") if achieved else (entry.get("lockedDescription") or entry.get("description"))
        desc = str(desc_raw).strip() if isinstance(desc_raw, str) and desc_raw.strip() else None

        prog = entry.get("progression") if isinstance(entry.get("progression"), dict) else {}
        unlocked_at = _parse_xbox_timestamp(prog.get("timeUnlocked")) if achieved else None

        prog_cur: float | None = None
        prog_tgt: float | None = None
        reqs = prog.get("requirements") if isinstance(prog.get("requirements"), list) else []
        if reqs and isinstance(reqs[0], dict):
            try:
                raw_tgt = reqs[0].get("target")
                raw_cur = reqs[0].get("current")
                if raw_tgt is not None:
                    t_val = float(raw_tgt)
                    if t_val > 1:
                        prog_tgt = t_val
                        prog_cur = float(raw_cur) if raw_cur is not None else (t_val if achieved else 0.0)
            except (TypeError, ValueError):
                prog_cur = None
                prog_tgt = None

        gamerscore: int | None = None
        rewards = entry.get("rewards") if isinstance(entry.get("rewards"), list) else []
        for rew in rewards:
            if isinstance(rew, dict) and str(rew.get("type") or "").lower() == "gamerscore":
                try:
                    gamerscore = int(rew.get("value"))
                except (TypeError, ValueError):
                    pass
                break

        icon_url: str | None = None
        media = entry.get("mediaAssets") if isinstance(entry.get("mediaAssets"), list) else []
        for m in media:
            if isinstance(m, dict):
                cand = _normalize_icon_url(m.get("url"))
                if cand:
                    icon_url = cand
                    break

        rarity_percent: float | None = None
        rarity = entry.get("rarity") if isinstance(entry.get("rarity"), dict) else {}
        raw_pct = rarity.get("currentPercentage")
        if raw_pct is not None and not isinstance(raw_pct, bool):
            try:
                val = round(float(raw_pct), 2)
                if 0.0 <= val <= 100.0:
                    rarity_percent = val
            except (TypeError, ValueError):
                rarity_percent = None

        payload: dict[str, Any] = {
            "xbox_title_id": tid,
            "xbox_achievement_id": aid,
        }
        if gamerscore is not None:
            payload["gamerscore"] = gamerscore

        items.append(
            ImportedAchievement(
                key=f"xbox_{tid}_{aid}",
                title=title,
                description=desc,
                achieved=achieved,
                unlocked_at=unlocked_at,
                payload=payload,
                platform="xbox",
                icon_url=icon_url,
                is_hidden=is_secret,
                rarity_percent=rarity_percent,
                progress_current=prog_cur,
                progress_target=prog_tgt,
            )
        )
    return items


def _devices_from_xbox(raw_devices: tuple[str, ...]) -> list[str]:
    devs: set[str] = {"xbox"}
    for d in raw_devices:
        low = d.lower()
        if "pc" in low or "win" in low:
            devs.add("pc")
    return sorted(devs)


def sync_xbox_account(
    conn: sqlite3.Connection,
    *,
    api_key: str,
    data_dir: Path,
    limit: int | None = None,
    fetcher: HttpFetcher | None = None,
    clock: Clock = utc_now,
) -> XboxSyncSummary:
    """Read-only sync of played Xbox / PC Game Pass titles and achievements."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["xbox"],
        data_dir=data_dir,
        required_permission="network:xbox",
    )
    http = _make_fetcher(api_key, fetcher)

    xuid: str | None = None
    gamertag: str | None = None
    try:
        xuid, gamertag = fetch_xbox_account(api_key=api_key, data_dir=data_dir, fetcher=http)
    except AdapterError:
        pass

    titles = fetch_xbox_titles(api_key=api_key, data_dir=data_dir, fetcher=http)
    selected = titles[: max(1, int(limit))] if limit is not None else titles

    titles_synced = 0
    games_created = 0
    definitions_seen = 0
    newly_unlocked = 0
    already_unlocked = 0
    skipped_errors = 0

    for title in selected:
        if title.total_achievements <= 0 and title.current_achievements <= 0:
            continue
        try:
            items = fetch_xbox_title_achievements(
                api_key=api_key,
                title_id=title.title_id,
                data_dir=data_dir,
                fetcher=http,
            )
        except AdapterError:
            skipped_errors += 1
            continue
        if not items:
            continue

        existing = find_game_by_external_id(conn, "xbox", title.title_id)
        if existing is None:
            existing = find_game_loose(conn, title.name)
        if existing is None:
            game_id = add_game(conn, title.name, clock=clock)
            games_created += 1
        else:
            game_id = existing.id

        set_external_id(conn, game_id, "xbox", title.title_id)
        if title.display_image:
            with conn:
                conn.execute(
                    "UPDATE games SET icon_url = coalesce(icon_url, ?) WHERE id = ?",
                    (title.display_image, game_id),
                )

        res = record_imported_achievements(
            conn,
            game_id=game_id,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="xbox",
            items=items,
            clock=clock,
        )
        sync_derived_platinums(conn, game_id=game_id, clock=clock)

        titles_synced += 1
        definitions_seen += res.definitions_seen
        newly_unlocked += res.newly_unlocked
        already_unlocked += res.already_unlocked

    return XboxSyncSummary(
        gamertag=gamertag,
        xuid=xuid,
        titles_seen=len(titles),
        titles_synced=titles_synced,
        games_created=games_created,
        definitions_seen=definitions_seen,
        newly_unlocked=newly_unlocked,
        already_unlocked=already_unlocked,
        skipped_errors=skipped_errors,
    )
