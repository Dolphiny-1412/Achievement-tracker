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


def _extract_user_stat_values(user_bin: Path) -> dict[str, float]:
    """Return ``stat_id -> numeric value`` for integer/float stats in ``UserGameStats_*.bin``."""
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
    vals: dict[str, float] = {}
    for stat_id, entry in container.items():
        if isinstance(entry, dict):
            raw = entry.get("data")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                vals[str(stat_id)] = float(raw)
    return vals


def _resolve_user_bin(
    stats_dir: Path,
    app_id: str,
    preferred_acct_id: str | None,
    *,
    strict_account: bool = False,
) -> tuple[Path | None, dict[str, tuple[int, dict[str, int]]]]:
    """Locate the best ``UserGameStats_<acct>_<appid>.bin`` for ``app_id`` (handles multi-account PCs)."""
    preferred_bin = (
        (stats_dir / f"UserGameStats_{preferred_acct_id}_{app_id}.bin")
        if preferred_acct_id
        else None
    )
    preferred_unlocks: dict[str, tuple[int, dict[str, int]]] = {}
    if preferred_bin is not None and preferred_bin.is_file():
        preferred_unlocks = _extract_user_unlocks(preferred_bin)
        has_any_unlock = any(mask != 0 for mask, _times in preferred_unlocks.values())
        if strict_account or has_any_unlock:
            return preferred_bin, preferred_unlocks

    # Look for sibling UserGameStats_*_<appid>.bin files (e.g. second Steam account on same PC)
    candidates: list[tuple[int, int, Path, dict[str, tuple[int, dict[str, int]]]]] = []
    for cand in stats_dir.glob(f"UserGameStats_*_{app_id}.bin"):
        parts = cand.stem.split("_")
        if len(parts) != 3 or not parts[1].isdigit() or parts[2] != app_id:
            continue
        unlocks = _extract_user_unlocks(cand)
        unlocked_bits = sum(bin(mask).count("1") for mask, _t in unlocks.values())
        try:
            mtime = cand.stat().st_mtime_ns
        except OSError:
            mtime = 0
        candidates.append((unlocked_bits, mtime, cand, unlocks))

    if candidates:
        candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
        best_bits, _mt, best_path, best_unlocks = candidates[0]
        if best_bits > 0 or preferred_bin is None or not preferred_bin.is_file():
            return best_path, best_unlocks

    return preferred_bin, preferred_unlocks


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
    user_bin, user_unlocks = _resolve_user_bin(
        sdir, aid, acct_id, strict_account=bool(steam_id)
    )
    user_stat_vals = _extract_user_stat_values(user_bin) if user_bin else {}

    # Map numeric stat names (from schema) -> user's current stat value for Steam progress bars
    stat_val_by_name: dict[str, float] = {}
    for sid_k, sinfo in stats.items():
        if not isinstance(sinfo, dict):
            continue
        sname = str(sinfo.get("name") or "").strip()
        if sname and str(sid_k) in user_stat_vals:
            stat_val_by_name[sname.casefold()] = user_stat_vals[str(sid_k)]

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

            prog_cur: float | None = None
            prog_target: float | None = None
            prog_node = binfo.get("progress")
            if isinstance(prog_node, dict):
                raw_max = prog_node.get("max_val")
                try:
                    t_val = float(raw_max) if raw_max is not None else 0.0
                except (TypeError, ValueError):
                    t_val = 0.0
                if t_val > 0:
                    prog_target = t_val
                    val_node = prog_node.get("value")
                    op1 = (
                        str(val_node.get("operand1") or "").strip().casefold()
                        if isinstance(val_node, dict)
                        else ""
                    )
                    if achieved:
                        prog_cur = t_val
                    elif op1 and op1 in stat_val_by_name:
                        prog_cur = max(0.0, min(t_val, stat_val_by_name[op1]))
                    else:
                        prog_cur = 0.0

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
                    progress_current=prog_cur,
                    progress_target=prog_target,
                )
            )
    return items
