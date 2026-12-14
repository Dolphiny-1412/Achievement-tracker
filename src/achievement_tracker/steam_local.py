"""Offline, keyless Steam achievement reader using Steam's local ``appcache/stats`` cache.

Why this exists:
* Reading Steam's own local binary VDF cache files
  (``<Steam>/appcache/stats/UserGameStatsSchema_<appid>.bin`` and
  ``UserGameStats_<accountid>_<appid>.bin``) works **100% offline**, requires
  **no Steam Web API key**, and works even when a user's Steam profile or
  Game details are set to Private.
* Strictly read-only: never modifies Steam files, never writes achievements,
  and never interacts with Steam's process or DRM.
"""

from __future__ import annotations

import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .discovery import find_local_steam_id, find_steam_root
from .plugins import ImportedAchievement

_STEAMID64_BASE = 76561197960265728
_MAX_VDF_DEPTH = 64
_STEAM_ICON_CDN = "https://shared.fastly.steamstatic.com/community_assets/images/apps"


class LocalSteamError(RuntimeError):
    """Could not parse or locate local Steam achievement cache files."""


def steamid64_to_account_id(steam_id64: str | int) -> str:
    """Convert a 64-bit SteamID to the 32-bit account ID used in ``UserGameStats_*.bin``."""
    raw = str(steam_id64).strip()
    if not raw.isdigit():
        raise LocalSteamError(f"invalid SteamID64: {steam_id64!r}")
    val = int(raw)
    if val >= _STEAMID64_BASE:
        return str(val - _STEAMID64_BASE)
    return str(val)


def parse_binary_vdf(data: bytes) -> dict[str, Any]:
    """Parse Valve's binary VDF format with strict bounds and depth checks."""
    pos = 0
    length = len(data)

    def read_cstr() -> str:
        nonlocal pos
        try:
            end = data.index(b"\x00", pos)
        except ValueError as exc:
            raise LocalSteamError("unterminated string in binary VDF") from exc
        text = data[pos:end].decode("utf-8", errors="replace")
        pos = end + 1
        return text

    def read_wstr() -> str:
        nonlocal pos
        start = pos
        while pos + 1 < length:
            if data[pos] == 0 and data[pos + 1] == 0:
                text = data[start:pos].decode("utf-16-le", errors="replace")
                pos += 2
                return text
            pos += 2
        raise LocalSteamError("unterminated wide string in binary VDF")

    def read_struct(fmt: str, size: int) -> Any:
        nonlocal pos
        if pos + size > length:
            raise LocalSteamError("truncated value in binary VDF")
        val = struct.unpack_from(fmt, data, pos)[0]
        pos += size
        return val

    def read_map(depth: int = 0) -> dict[str, Any]:
        nonlocal pos
        if depth > _MAX_VDF_DEPTH:
            raise LocalSteamError("binary VDF nesting exceeds safety limit")
        out: dict[str, Any] = {}
        while pos < length:
            tag = data[pos]
            pos += 1
            if tag == 0x08:
                break
            key = read_cstr()
            if tag == 0x00:
                val: Any = read_map(depth + 1)
            elif tag == 0x01:
                val = read_cstr()
            elif tag == 0x02:
                val = read_struct("<i", 4)
            elif tag == 0x03:
                val = read_struct("<f", 4)
            elif tag in (0x04, 0x06):
                val = read_struct("<I", 4)
            elif tag == 0x05:
                val = read_wstr()
            elif tag == 0x07:
                val = read_struct("<Q", 8)
            elif tag == 0x0A:
                val = read_struct("<q", 8)
            else:
                raise LocalSteamError(f"unsupported binary VDF tag 0x{tag:02x} at byte {pos - 1}")
            out[key] = val
        return out

    return read_map(0)


def _pick_localized_text(val: Any) -> str | None:
    if isinstance(val, str):
        clean = val.strip()
        return clean or None
    if isinstance(val, dict):
        for lang in ("english", "English"):
            v = val.get(lang)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for k, v in val.items():
            if k.lower() != "token" and isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _icon_url_from_filename(app_id: str, raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    name = raw.strip().lstrip("/")
    if not name or "/" in name or "\\" in name or "." not in name:
        return None
    return f"{_STEAM_ICON_CDN}/{app_id}/{name}"


def _find_stats_dir(steam_root: Path | None = None) -> Path | None:
    root = steam_root or find_steam_root()
    if root is None:
        return None
    candidate = root / "appcache" / "stats"
    return candidate if candidate.is_dir() else None


def _detect_account_id(stats_dir: Path, steam_root: Path | None, steam_id: str | None) -> str | None:
    if steam_id:
        return steamid64_to_account_id(steam_id)
    local_sid = find_local_steam_id(steam_root)
    if local_sid:
        return steamid64_to_account_id(local_sid)
    # Fallback: pick the most common account ID present in UserGameStats_<acct>_<appid>.bin
    counts: dict[str, int] = {}
    for f in stats_dir.glob("UserGameStats_*_*.bin"):
        parts = f.stem.split("_")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            counts[parts[1]] = counts.get(parts[1], 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _extract_user_unlocks(user_bin: Path) -> dict[str, tuple[int, dict[str, int]]]:
    """Return ``stat_id -> (bitmask, {bit_index: unix_epoch})`` from ``UserGameStats_*.bin``."""
    if not user_bin.is_file():
        return {}
    try:
        parsed = parse_binary_vdf(user_bin.read_bytes())
    except (OSError, LocalSteamError):
        return {}
    container = parsed.get("cache") if isinstance(parsed.get("cache"), dict) else None
    if container is None and len(parsed) == 1:
        only_val = next(iter(parsed.values()))
        if isinstance(only_val, dict):
            container = only_val
    if not isinstance(container, dict):
        return {}

    unlocks: dict[str, tuple[int, dict[str, int]]] = {}
    for stat_id, entry in container.items():
        if not isinstance(entry, dict):
            continue
        raw_mask = entry.get("data")
        if not isinstance(raw_mask, int):
            continue
        times: dict[str, int] = {}
        raw_times = entry.get("AchievementTimes") or entry.get("achievementtimes")
        if isinstance(raw_times, dict):
            for bit_k, ts in raw_times.items():
                if isinstance(ts, int):
                    u_ts = ts & 0xFFFFFFFF
                    if u_ts > 0:
                        times[str(bit_k)] = u_ts
        unlocks[str(stat_id)] = (raw_mask & 0xFFFFFFFF, times)
    return unlocks


def read_local_steam_achievements(
    app_id: str | int,
    *,
    steam_root: Path | None = None,
    steam_id: str | None = None,
    stats_dir: Path | None = None,
) -> list[ImportedAchievement]:
    """Read Steam achievement definitions + local unlock state offline for one AppID.

    Returns an empty list if no local schema cache exists for ``app_id``.
    """
    aid = str(app_id).strip()
    if not aid.isdigit():
        raise LocalSteamError(f"Steam app_id must be numeric, got {app_id!r}")

    sdir = stats_dir or _find_stats_dir(steam_root)
    if sdir is None or not sdir.is_dir():
        return []

    schema_bin = sdir / f"UserGameStatsSchema_{aid}.bin"
    if not schema_bin.is_file():
        return []

    parsed = parse_binary_vdf(schema_bin.read_bytes())
    if not parsed:
        return []
    top = parsed.get(aid) if isinstance(parsed.get(aid), dict) else next(iter(parsed.values()))
    if not isinstance(top, dict):
        return []
    stats = top.get("stats")
    if not isinstance(stats, dict):
        return []

    acct_id = _detect_account_id(sdir, steam_root, steam_id)
    user_unlocks = (
        _extract_user_unlocks(sdir / f"UserGameStats_{acct_id}_{aid}.bin") if acct_id else {}
    )

    items: list[ImportedAchievement] = []
    for stat_id, sinfo in stats.items():
        if not isinstance(sinfo, dict):
            continue
        stype = sinfo.get("type")
        is_ach_stat = (
            (isinstance(stype, str) and stype.upper() in ("ACHIEVEMENTS", "GROUPACHIEVEMENTS"))
            or stype == 4
        )
        bits = sinfo.get("bits")
        if not is_ach_stat or not isinstance(bits, dict) or not bits:
            continue

        mask, bit_times = user_unlocks.get(str(stat_id), (0, {}))
        for bit_key, binfo in bits.items():
            if not isinstance(binfo, dict):
                continue
            apiname = str(binfo.get("name") or "").strip()
            if not apiname:
                continue
            display = binfo.get("display") if isinstance(binfo.get("display"), dict) else {}
            title = _pick_localized_text(display.get("name")) or apiname
            desc = _pick_localized_text(display.get("desc"))
            icon_url = _icon_url_from_filename(aid, display.get("icon"))
            icon_locked_url = _icon_url_from_filename(aid, display.get("icon_gray"))
            raw_hidden = display.get("hidden")
            is_hidden = bool(
                raw_hidden is True
                or (isinstance(raw_hidden, int) and raw_hidden != 0)
                or (isinstance(raw_hidden, str) and raw_hidden.strip().lower() in ("1", "true", "yes"))
            )

            achieved = False
            unlocked_at: datetime | None = None
            if str(bit_key).isdigit():
                bit_idx = int(bit_key)
                if 0 <= bit_idx < 32 and (mask & (1 << bit_idx)):
                    achieved = True
                    ts = bit_times.get(str(bit_key))
                    if ts:
                        unlocked_at = datetime.fromtimestamp(ts, tz=timezone.utc)

            items.append(
                ImportedAchievement(
                    key=apiname,
                    title=title,
                    description=desc,
                    achieved=achieved,
                    unlocked_at=unlocked_at,
                    payload={"steam_appid": int(aid), "source_method": "local_steam_cache"},
                    platform="steam",
                    icon_url=icon_url,
                    icon_locked_url=icon_locked_url,
                    is_hidden=is_hidden,
                )
            )
    return items
