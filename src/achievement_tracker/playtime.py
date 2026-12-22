"""Cross-platform playtime sync (PSN + Steam offline/online + manual external platforms).

Stores per-platform playtime in ``game_platform_playtime`` and combines it
cleanly with local PC sessions without double-counting Steam PC sessions.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence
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
from .timeutil import Clock, from_iso, to_iso, utc_now

_PSN_GAMELIST_URL = "https://m.np.playstation.com/api/gamelist/v2/users/me/titles"
_STEAM_OWNED_GAMES_URL = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
_STEAM_API_HOSTS = frozenset({"api.steampowered.com"})

_ISO_DUR_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$",
    re.I,
)
_VDF_APP_PLAYTIME_RE = re.compile(r'"(\d+)"\s*\{\s*[^}]*?"Playtime"\s*"(\d+)"', re.S | re.I)

VALID_PLAYTIME_PLATFORMS = frozenset({"psn", "steam", "epic", "gog", "xbox", "switch", "save", "other"})
_PC_LAUNCHER_PLATFORMS = frozenset({"steam", "epic", "gog"})
_PC_SAVE_PLATFORMS = frozenset({"save"})
_ALL_PC_PLATFORMS = _PC_LAUNCHER_PLATFORMS | _PC_SAVE_PLATFORMS

# Maximum plausible playtime in a save file (50,000 hours) — prevents Unix timestamps (e.g. 1.7e9)
# from ever being misclassified as playtime seconds.
_MAX_SAVE_PLAYTIME_SECONDS = 50_000.0 * 3600.0
_MAX_SAVE_FILE_BYTES = 8 * 1024 * 1024

_SAVE_SECONDS_KEYS = frozenset(
    {
        "playtime",
        "play_time",
        "playtimeseconds",
        "playtime_seconds",
        "play_time_seconds",
        "secondsplayed",
        "seconds_played",
        "totalplaytime",
        "total_playtime",
        "totalplaytimeseconds",
        "total_playtime_seconds",
        "timeplayed",
        "time_played",
        "totaltimeplayed",
        "total_time_played",
        "elapsedtime",
        "elapsed_time",
        "gametime",
        "game_time",
        "timespent",
        "time_spent",
    }
)
_SAVE_MINUTES_KEYS = frozenset(
    {
        "playtimeminutes",
        "playtime_minutes",
        "play_time_minutes",
        "minutesplayed",
        "minutes_played",
        "totalplaytimeminutes",
        "total_playtime_minutes",
    }
)
_SAVE_HOURS_KEYS = frozenset(
    {
        "playtimehours",
        "playtime_hours",
        "play_time_hours",
        "hoursplayed",
        "hours_played",
    }
)
_SAVE_MS_KEYS = frozenset(
    {
        "playtimems",
        "playtime_ms",
        "play_time_ms",
        "millisecondsplayed",
        "milliseconds_played",
        "totalmillisecondsplayed",
    }
)
_HMS_RE = re.compile(r"^\s*(\d{1,5}):([0-5]\d)(?::([0-5]\d(?:\.\d+)?))?\s*$")
_INI_PLAYTIME_RE = re.compile(
    r"^\s*([a-zA-Z0-9_]+)\s*=\s*([^\r\n#;]+)",
    re.MULTILINE,
)
_SAVE_TITLE_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_SAVE_FOLDER_HINTS = ("saves", "save", "savedata", "saved", "profile", "profiles", "userdata", "steamdata", "stats")
_SAVE_FILE_EXTS = frozenset({".json", ".ini", ".cfg", ".xml", ".sav", ".dat", ".fun", ".save"})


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


def local_seconds_after(sessions: Sequence[Mapping[str, Any]], cutoff_iso: str | None) -> float:
    """Return total local PC session seconds recorded strictly after ``cutoff_iso``."""
    if not cutoff_iso or not sessions:
        return 0.0
    try:
        cutoff_dt = from_iso(cutoff_iso)
    except ValueError:
        return 0.0
    total_after = 0.0
    for r in sessions:
        stop_iso = r["ended_at"] or r["last_seen_at"]
        if not stop_iso:
            continue
        try:
            start_dt = from_iso(r["started_at"])
            stop_dt = from_iso(stop_iso)
        except ValueError:
            continue
        if stop_dt <= cutoff_dt:
            continue
        eff_start = start_dt if start_dt > cutoff_dt else cutoff_dt
        if stop_dt > eff_start:
            total_after += (stop_dt - eff_start).total_seconds()
    return total_after


def combine_game_playtime(
    local_pc_seconds: float,
    platform_playtime: Mapping[str, float],
    *,
    combine: bool = True,
    local_after_sync: Mapping[str, float] | None = None,
) -> tuple[float, dict[str, float]]:
    """Combine local PC sessions with synced external/save playtimes without double-counting or drops.

    Rules:
    - If ``combine=False``, returns only local PC session playtime.
    - Console/separate platforms (``psn``, ``xbox``, ``switch``, ``other``) add directly.
    - PC launcher totals (``steam``, ``epic``, ``gog``) and local ``save`` counters start the
      PC playtime counter at that high-water mark, add any local PC sessions recorded AFTER
      their ``synced_at`` timestamp (via ``local_after_sync``) so live sessions tick upward
      immediately, and reconcile against ``local_pc_seconds`` with ``max(...)`` so playtime
      never double-counts and never decreases.
    """
    local = max(0.0, float(local_pc_seconds or 0.0))
    if not combine or not platform_playtime:
        bd = {"pc": round(local, 1)} if local > 0 else {}
        return round(local, 3), bd

    after_map = local_after_sync or {}
    breakdown: dict[str, float] = {}
    pc_launcher_sum = 0.0
    pc_launcher_after_vals: list[float] = []
    save_sec = 0.0
    save_after = 0.0
    separate_sum = 0.0
    for raw_plat, raw_sec in platform_playtime.items():
        sec = max(0.0, float(raw_sec or 0.0))
        if sec <= 0:
            continue
        p = str(raw_plat).strip().lower()
        breakdown[p] = round(sec, 1)
        if p in _PC_SAVE_PLATFORMS:
            save_sec = max(save_sec, sec)
            save_after = max(0.0, float(after_map.get(p, 0.0) or 0.0))
        elif p in _PC_LAUNCHER_PLATFORMS:
            pc_launcher_sum += sec
            pc_launcher_after_vals.append(max(0.0, float(after_map.get(p, 0.0) or 0.0)))
        else:
            separate_sum += sec

    if local > 0:
        breakdown["pc_local"] = round(local, 1)

    pc_launcher_effective = (
        pc_launcher_sum + (min(pc_launcher_after_vals) if pc_launcher_after_vals else 0.0)
        if pc_launcher_sum > 0
        else 0.0
    )
    save_effective = (save_sec + save_after) if save_sec > 0 else 0.0
    pc_total = max(local, pc_launcher_effective, save_effective)
    total = pc_total + separate_sum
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


def upsert_monotonic_platform_playtime(
    conn: sqlite3.Connection,
    game_id: int,
    platform: str,
    playtime_seconds: float,
    *,
    clock: Clock = utc_now,
) -> bool:
    """Monotonically raise a game's synced playtime baseline — NEVER lowers the effective counter.

    For PC baselines (``save``, ``steam``, ``epic``, ``gog``), only advances
    ``(playtime_seconds, synced_at)`` when ``playtime_seconds`` strictly exceeds
    the existing baseline PLUS any local PC sessions already accumulated after
    the previous ``synced_at``. Returns ``True`` if the stored baseline increased.
    """
    plat = platform.strip().lower()
    if plat not in VALID_PLAYTIME_PLATFORMS:
        raise ValueError(f"platform must be one of {sorted(VALID_PLAYTIME_PLATFORMS)}")
    sec = round(float(playtime_seconds), 1)
    if sec <= 0:
        return False
    now_iso = to_iso(clock())
    with transaction(conn):
        row = conn.execute(
            "SELECT playtime_seconds, synced_at FROM game_platform_playtime WHERE game_id = ? AND lower(platform) = ?",
            (game_id, plat),
        ).fetchone()
        if row is not None:
            old_sec = float(row["playtime_seconds"] or 0.0)
            old_synced = str(row["synced_at"] or "")
            effective_old = old_sec
            if plat in _ALL_PC_PLATFORMS and old_synced:
                sess_rows = conn.execute(
                    "SELECT started_at, ended_at, last_seen_at FROM sessions WHERE game_id = ?",
                    (game_id,),
                ).fetchall()
                effective_old = old_sec + local_seconds_after(sess_rows, old_synced)
            if sec <= effective_old:
                return False
            conn.execute(
                "UPDATE game_platform_playtime SET playtime_seconds = ?, synced_at = ? WHERE game_id = ? AND lower(platform) = ?",
                (sec, now_iso, game_id, plat),
            )
            return True
        conn.execute(
            "INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at) VALUES (?, ?, ?, ?)",
            (game_id, plat, sec, now_iso),
        )
        return True


def load_all_platform_playtime_with_synced(
    conn: sqlite3.Connection,
) -> dict[int, dict[str, tuple[float, str]]]:
    """Return ``{game_id: {platform: (playtime_seconds, synced_at)}}`` for all games."""
    out: dict[int, dict[str, tuple[float, str]]] = {}
    for row in conn.execute(
        "SELECT game_id, lower(platform) AS plat, playtime_seconds, synced_at FROM game_platform_playtime"
    ):
        sec = float(row["playtime_seconds"] or 0.0)
        if sec > 0:
            out.setdefault(int(row["game_id"]), {})[str(row["plat"])] = (
                sec,
                str(row["synced_at"] or ""),
            )
    return out


def load_all_platform_playtime(conn: sqlite3.Connection) -> dict[int, dict[str, float]]:
    """Return ``{game_id: {platform: playtime_seconds}}`` for all games."""
    raw = load_all_platform_playtime_with_synced(conn)
    return {gid: {p: pair[0] for p, pair in pmap.items()} for gid, pmap in raw.items()}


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

    updated_count = 0
    if totals_by_gid:
        for gid, sec in totals_by_gid.items():
            if upsert_monotonic_platform_playtime(conn, gid, "psn", sec, clock=clock):
                updated_count += 1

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

    if totals_by_gid:
        for gid, sec in totals_by_gid.items():
            upsert_monotonic_platform_playtime(conn, gid, "steam", sec, clock=clock)

    return PlaytimeSyncSummary(
        platform="steam",
        games_updated=len(totals_by_gid),
        total_hours_synced=round(sum(totals_by_gid.values()) / 3600.0, 2),
    )


def _parse_playtime_value(key_lower: str, raw: Any) -> float | None:
    """Convert a save-file playtime value for ``key_lower`` into validated seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    sec: float | None = None
    if isinstance(raw, str):
        s = raw.strip().strip('"').strip("'")
        if not s:
            return None
        m_hms = _HMS_RE.match(s)
        if m_hms:
            h = float(m_hms.group(1))
            m = float(m_hms.group(2))
            sc = float(m_hms.group(3) or 0.0)
            sec = h * 3600.0 + m * 60.0 + sc
        else:
            try:
                num = float(s)
            except ValueError:
                return None
            sec = _scale_playtime_number(key_lower, num)
    elif isinstance(raw, (int, float)):
        sec = _scale_playtime_number(key_lower, float(raw))
    if sec is None or not math.isfinite(sec) or sec <= 0.0 or sec > _MAX_SAVE_PLAYTIME_SECONDS:
        return None
    return sec


def _scale_playtime_number(key_lower: str, num: float) -> float | None:
    if not math.isfinite(num) or num <= 0.0:
        return None
    if key_lower in _SAVE_MS_KEYS:
        return num / 1000.0
    if key_lower in _SAVE_MINUTES_KEYS:
        return num * 60.0
    if key_lower in _SAVE_HOURS_KEYS:
        return num * 3600.0
    if key_lower in _SAVE_SECONDS_KEYS:
        return num
    return None


def _all_save_playtime_keys() -> frozenset[str]:
    return _SAVE_SECONDS_KEYS | _SAVE_MINUTES_KEYS | _SAVE_HOURS_KEYS | _SAVE_MS_KEYS


def _extract_json_playtime(obj: Any, *, depth: int = 0) -> float | None:
    if depth > 4:
        return None
    best: float | None = None
    valid_keys = _all_save_playtime_keys()
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in valid_keys:
                cand = _parse_playtime_value(kl, v)
                if cand is not None and (best is None or cand > best):
                    best = cand
            elif isinstance(v, (Mapping, list)):
                sub = _extract_json_playtime(v, depth=depth + 1)
                if sub is not None and (best is None or sub > best):
                    best = sub
    elif isinstance(obj, list):
        for item in obj[:64]:
            if isinstance(item, (Mapping, list)):
                sub = _extract_json_playtime(item, depth=depth + 1)
                if sub is not None and (best is None or sub > best):
                    best = sub
    return best


def extract_playtime_from_save_file(path: Path) -> float | None:
    """Safely read playtime (in seconds) from a JSON, INI, or XML local save file.

    Strictly read-only, rejects files > 8 MiB, rejects XXE/DOCTYPE XML, and
    validates that values are finite and <= 50,000 hours.
    """
    try:
        st = path.stat()
        if not path.is_file() or st.st_size <= 0 or st.st_size > _MAX_SAVE_FILE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    # Skip binary blobs quickly (NUL byte in first 512 bytes)
    if b"\x00" in raw[:512]:
        return None
    text = raw.decode("utf-8-sig", errors="ignore").strip()
    if not text:
        return None
    valid_keys = _all_save_playtime_keys()

    # 1. JSON (works for .json, .sav, .dat, .fun, .save when plain JSON)
    if text[0] in "{[":
        try:
            parsed = json.loads(text)
            hit = _extract_json_playtime(parsed)
            if hit is not None:
                return hit
        except json.JSONDecodeError:
            pass

    # 2. XML (Stardew Valley <millisecondsPlayed>, Unity XML saves, etc.)
    if text.startswith("<"):
        upper_head = text[:512].upper()
        if "<!DOCTYPE" not in upper_head and "<!ENTITY" not in upper_head:
            try:
                root = ET.fromstring(text)
                best: float | None = None
                for elem in root.iter():
                    tag = elem.tag.rsplit("}", 1)[-1].strip().lower()
                    if tag in valid_keys and elem.text:
                        cand = _parse_playtime_value(tag, elem.text)
                        if cand is not None and (best is None or cand > best):
                            best = cand
                    for ak, av in elem.attrib.items():
                        akl = ak.rsplit("}", 1)[-1].strip().lower()
                        if akl in valid_keys:
                            cand = _parse_playtime_value(akl, av)
                            if cand is not None and (best is None or cand > best):
                                best = cand
                if best is not None:
                    return best
            except ET.ParseError:
                pass

    # 3. INI / key=value text files
    if path.suffix.lower() in (".ini", ".cfg", ".txt", ".sav", ".dat", ".save"):
        best_ini: float | None = None
        for m in _INI_PLAYTIME_RE.finditer(text):
            kl = m.group(1).strip().lower()
            if kl in valid_keys:
                cand = _parse_playtime_value(kl, m.group(2))
                if cand is not None and (best_ini is None or cand > best_ini):
                    best_ini = cand
        if best_ini is not None:
            return best_ini

    return None


def _norm_save_name(name: str) -> str:
    return _SAVE_TITLE_CLEAN_RE.sub("", name.casefold())


def _scan_dir_for_save_playtime(folder: Path, *, max_files: int = 24) -> float:
    """Return the highest valid playtime (seconds) found among save files in ``folder`` (depth <= 2)."""
    best = 0.0
    checked = 0
    queue: list[tuple[Path, int]] = [(folder, 0)]
    while queue and checked < max_files:
        cur, depth = queue.pop(0)
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for ent in entries:
            if checked >= max_files:
                break
            try:
                if ent.is_dir() and not ent.is_symlink():
                    if depth < 2 and not ent.name.startswith("."):
                        queue.append((ent, depth + 1))
                    continue
                if not ent.is_file():
                    continue
            except OSError:
                continue
            ext = ent.suffix.lower()
            # Allow known save extensions OR extensionless XML/JSON files (e.g. Stardew Valley SaveGameInfo)
            if ext not in _SAVE_FILE_EXTS and ext != "":
                continue
            checked += 1
            sec = extract_playtime_from_save_file(ent)
            if sec is not None and sec > best:
                best = sec
    return best


def _default_save_playtime_roots() -> list[Path]:
    cands: list[Path] = []
    for env_key in ("APPDATA", "LOCALAPPDATA"):
        val = os.environ.get(env_key)
        if val:
            cands.append(Path(val))
    home = Path.home()
    cands.extend(
        [
            home / "AppData" / "LocalLow",
            home / "Documents" / "My Games",
            home / "Documents",
            home / "Saved Games",
        ]
    )
    out: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        try:
            if not p.is_dir():
                continue
            k = str(p.resolve()).casefold()
        except OSError:
            continue
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def sync_save_playtime(
    conn: sqlite3.Connection,
    *,
    game_id: int | None = None,
    search_roots: Sequence[Path] | None = None,
    clock: Clock = utc_now,
) -> PlaytimeSyncSummary:
    """Scan local game save folders for self-describing playtime counters and store monotonically.

    Playtime discovered in save files seeds the game's starting playtime counter
    (platform ``'save'``) and NEVER lowers an already higher counter.
    """
    sql = "SELECT id, name FROM games WHERE category = 'game' AND hidden = 0"
    params: tuple = ()
    if game_id is not None:
        sql += " AND id = ?"
        params = (game_id,)
    game_rows = conn.execute(sql, params).fetchall()
    if not game_rows:
        return PlaytimeSyncSummary(platform="save", games_updated=0, total_hours_synced=0.0)

    # Index matching save folders across standard roots (depth 1 and 2, e.g. <Studio>/<Game>)
    roots = list(search_roots) if search_roots is not None else _default_save_playtime_roots()
    folders_by_norm: dict[str, list[Path]] = {}
    for root in roots:
        try:
            if not root.is_dir():
                continue
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for c in children:
            try:
                if not c.is_dir() or c.is_symlink() or c.name.startswith("."):
                    continue
            except OSError:
                continue
            nk = _norm_save_name(c.name)
            if len(nk) >= 4:
                folders_by_norm.setdefault(nk, []).append(c)
            try:
                for gc in sorted(c.iterdir(), key=lambda p: p.name.lower())[:30]:
                    if gc.is_dir() and not gc.is_symlink() and not gc.name.startswith("."):
                        gnk = _norm_save_name(gc.name)
                        if len(gnk) >= 4:
                            folders_by_norm.setdefault(gnk, []).append(gc)
            except OSError:
                continue

    # Index game install_dir save subfolders
    exec_dirs: dict[int, list[Path]] = {}
    for er in conn.execute(
        "SELECT game_id, install_dir FROM game_executables WHERE excluded = 0 AND install_dir IS NOT NULL"
    ):
        raw_d = str(er["install_dir"] or "").strip()
        if raw_d and not raw_d.startswith("{DRIVE}:"):
            exec_dirs.setdefault(int(er["game_id"]), []).append(Path(raw_d))

    updated = 0
    total_sec = 0.0
    for g in game_rows:
        gid = int(g["id"])
        gname = str(g["name"])
        gnorm = _norm_save_name(gname)
        best_sec = 0.0

        # 1. Check matching folders under standard Windows save roots
        if len(gnorm) >= 4:
            for folder in folders_by_norm.get(gnorm, [])[:4]:
                sec = _scan_dir_for_save_playtime(folder)
                if sec > best_sec:
                    best_sec = sec

        # 2. Check known save subfolders inside the game's install_dir
        for idir in exec_dirs.get(gid, [])[:2]:
            for hint in _SAVE_FOLDER_HINTS:
                sub = idir / hint
                try:
                    if sub.is_dir():
                        sec = _scan_dir_for_save_playtime(sub, max_files=12)
                        if sec > best_sec:
                            best_sec = sec
                except OSError:
                    continue

        if best_sec > 0.0:
            total_sec += best_sec
            if upsert_monotonic_platform_playtime(conn, gid, "save", best_sec, clock=clock):
                updated += 1

    return PlaytimeSyncSummary(
        platform="save",
        games_updated=updated,
        total_hours_synced=round(total_sec / 3600.0, 2),
    )
