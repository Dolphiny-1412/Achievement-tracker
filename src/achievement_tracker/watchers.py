"""Declarative read-only file watchers and real-time watcher coordinator.

Architecture boundary (non-negotiable separation):
* Operation (b) Achievement detection: pure declarative evaluation over
  read-only local JSON, INI, or text log files (no ``eval``, no user code,
  no memory reading, no DRM bypass).
* Operation (d) Recording: delegated to :func:`unlocks.record_imported_achievements`
  with explicit provenance (``source='game_connector'``, ``origin='connector'``,
  ``verification_level='connector_reported'`` for declarative file watchers;
  ``source='emulator'`` for shadPS4; ``source='platform_import'`` for official
  local Steam ``.bin`` cache).
"""

from __future__ import annotations

import configparser
import ctypes
from ctypes import wintypes
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .plugins import ImportedAchievement
from .registry import find_game, list_external_ids, list_games
from .rpcs3 import RPCS3Error, discover_rpcs3_trophy_dirs, sync_rpcs3_trophy_dir
from .shadps4 import (
    ShadPS4Error,
    default_shadps4_roots,
    discover_shadps4_trophy_xmls,
    sync_shadps4_trophy_xml,
)
from .steam_local import (
    LocalSteamError,
    _detect_account_id,
    _find_stats_dir,
    read_local_steam_achievements,
)
from .timeutil import Clock, from_iso, to_iso, utc_now
from .unlocks import ImportRecordSummary, record_imported_achievements

WATCHER_SCHEMA_VERSION = 1
MAX_WATCH_FILE_BYTES = 2 * 1024 * 1024
MAX_REGEX_LENGTH = 200
VALID_FORMATS = frozenset({"json", "ini", "text_log", "json_map", "ini_map", "txt_lines"})
BULK_MAP_FORMATS = frozenset({"json_map", "ini_map", "txt_lines"})
VALID_OPS = frozenset({"truthy", "equals", "gte", "contains", "regex"})
VALID_GRADES = frozenset({"bronze", "silver", "gold", "platinum"})
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_EARNED_KEYS = (
    "earned",
    "achieved",
    "haveachieved",
    "have_achieved",
    "unlocked",
    "isunlocked",
    "is_unlocked",
    "completed",
    "complete",
    "done",
    "unlock",
    "state",
)
_TIME_KEYS = (
    "earned_time",
    "earnedtime",
    "unlock_time",
    "unlocktime",
    "timeunlocked",
    "time_unlocked",
    "achieved_time",
    "achievedtime",
    "unlocked_at",
    "timestamp",
    "time",
)
_NORM_KEY_RE = re.compile(r"[^a-z0-9]+")


def _decode_text_bytes(content: bytes) -> str:
    """Decode local achievement text files cleanly (supports UTF-8 BOM, UTF-16LE/BE, and CP1252)."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return content.decode("utf-16")
        except UnicodeDecodeError:
            pass
    if content.startswith(b"\xef\xbb\xbf"):
        return content.decode("utf-8-sig", errors="replace")
    # Heuristic BOM-less UTF-16LE (common on Windows INI tools): NUL at odd positions in prefix
    sample = content[:64]
    if len(sample) >= 4 and sample.count(0) >= len(sample) // 4:
        try:
            return content.decode("utf-16-le").lstrip("\ufeff")
        except UnicodeDecodeError:
            pass
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")
_CUR_PROGRESS_KEYS = ("curprogress", "cur_progress", "current_progress", "progress", "progress_current")
_MAX_PROGRESS_KEYS = ("maxprogress", "max_progress", "progress_target", "target")


class WatcherConfigError(ValueError):
    """A declarative watcher config file or rule is malformed."""


@dataclass(frozen=True)
class FileWatchRule:
    key: str
    title: str
    description: str | None
    op: str  # truthy | equals | gte | contains | regex
    selector: str | None = None  # dot path for json, "section.option" for ini
    section: str | None = None
    option: str | None = None
    value: Any = None
    pattern: str | None = None
    grade: str | None = None
    is_hidden: bool = False


@dataclass(frozen=True)
class FileWatchSpec:
    id: str
    game: str
    file_path: Path
    format: str  # json | ini | text_log | json_map | ini_map
    rules: tuple[FileWatchRule, ...] = ()


@dataclass(frozen=True)
class WatcherConfig:
    shadps4_dirs: tuple[Path, ...] = ()
    rpcs3_dirs: tuple[Path, ...] = ()
    appid_dirs: tuple[Path, ...] = ()
    file_watchers: tuple[FileWatchSpec, ...] = ()
    scan_install_dirs: bool = False


@dataclass(frozen=True)
class LiveWatchHit:
    source: str  # "steam_local" | "shadps4" | "rpcs3" | "file_watcher"
    game_id: int
    game_name: str
    newly_unlocked: int


# -- Config parsing & validation ----------------------------------------------


def _parse_watch_rule(raw: Any, fmt: str) -> FileWatchRule:
    if not isinstance(raw, Mapping):
        raise WatcherConfigError("watch rule must be a JSON object")
    key = str(raw.get("key") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not key or not _ID_RE.match(key):
        raise WatcherConfigError(f"invalid watch rule key {key!r}")
    if not title:
        raise WatcherConfigError(f"watch rule {key!r} requires a non-empty title")
    desc = raw.get("description")
    if desc is not None and not isinstance(desc, str):
        raise WatcherConfigError(f"watch rule {key!r} description must be a string")

    op = str(raw.get("op") or "").strip().lower()
    if op not in VALID_OPS:
        raise WatcherConfigError(f"watch rule {key!r} has unsupported op {op!r}")

    grade = raw.get("grade")
    if grade is not None:
        if not isinstance(grade, str) or grade.lower() not in VALID_GRADES:
            raise WatcherConfigError(f"watch rule {key!r} has invalid grade {grade!r}")
        grade = grade.lower()

    is_hidden = bool(raw.get("is_hidden", False))
    selector = raw.get("selector")
    section = raw.get("section")
    option = raw.get("option")
    value = raw.get("value")
    pattern = raw.get("pattern")

    if fmt == "json":
        if not isinstance(selector, str) or not selector.strip():
            raise WatcherConfigError(f"json watch rule {key!r} requires a non-empty selector")
        if op == "regex":
            raise WatcherConfigError(f"json watch rule {key!r} does not support regex op")
        if op in ("equals", "gte", "contains") and value is None:
            raise WatcherConfigError(f"json watch rule {key!r} op {op!r} requires 'value'")
    elif fmt == "ini":
        if not (isinstance(section, str) and section.strip() and isinstance(option, str) and option.strip()):
            raise WatcherConfigError(f"ini watch rule {key!r} requires 'section' and 'option'")
        if op == "regex":
            raise WatcherConfigError(f"ini watch rule {key!r} does not support regex op")
        if op in ("equals", "gte", "contains") and value is None:
            raise WatcherConfigError(f"ini watch rule {key!r} op {op!r} requires 'value'")
    elif fmt == "text_log":
        if op not in ("contains", "regex"):
            raise WatcherConfigError(f"text_log watch rule {key!r} only supports 'contains' or 'regex'")
        pat = pattern if pattern is not None else value
        if not isinstance(pat, str) or not pat:
            raise WatcherConfigError(f"text_log watch rule {key!r} requires a non-empty pattern/value")
        if op == "regex":
            if len(pat) > MAX_REGEX_LENGTH:
                raise WatcherConfigError(f"regex pattern exceeds {MAX_REGEX_LENGTH} characters")
            try:
                re.compile(pat)
            except re.error as exc:
                raise WatcherConfigError(f"invalid regex in rule {key!r}: {exc}") from exc
        pattern = pat

    return FileWatchRule(
        key=key,
        title=title,
        description=desc.strip() if isinstance(desc, str) and desc.strip() else None,
        op=op,
        selector=selector.strip() if isinstance(selector, str) else None,
        section=section.strip() if isinstance(section, str) else None,
        option=option.strip() if isinstance(option, str) else None,
        value=value,
        pattern=pattern,
        grade=grade,
        is_hidden=is_hidden,
    )


def parse_watcher_config(data: Any) -> WatcherConfig:
    if not isinstance(data, Mapping):
        raise WatcherConfigError("watcher config must be a JSON object")
    ver = data.get("schema_version", WATCHER_SCHEMA_VERSION)
    if isinstance(ver, bool) or ver != WATCHER_SCHEMA_VERSION:
        raise WatcherConfigError(f"unsupported watcher schema_version {ver!r}")

    raw_shad = data.get("shadps4_dirs", [])
    if not isinstance(raw_shad, list) or not all(isinstance(x, str) and x.strip() for x in raw_shad):
        raise WatcherConfigError("shadps4_dirs must be a list of directory paths")
    shad_dirs = tuple(Path(x.strip()) for x in raw_shad)

    raw_rpcs3 = data.get("rpcs3_dirs", [])
    if not isinstance(raw_rpcs3, list) or not all(isinstance(x, str) and x.strip() for x in raw_rpcs3):
        raise WatcherConfigError("rpcs3_dirs must be a list of directory paths")
    rpcs3_dirs = tuple(Path(x.strip()) for x in raw_rpcs3)

    raw_appid = data.get("appid_dirs", [])
    if not isinstance(raw_appid, list) or not all(isinstance(x, str) and x.strip() for x in raw_appid):
        raise WatcherConfigError("appid_dirs must be a list of directory paths")
    appid_dirs = tuple(Path(x.strip()) for x in raw_appid)

    raw_fw = data.get("file_watchers", [])
    if not isinstance(raw_fw, list):
        raise WatcherConfigError("file_watchers must be a list")

    specs: list[FileWatchSpec] = []
    seen_ids: set[str] = set()
    for item in raw_fw:
        if not isinstance(item, Mapping):
            raise WatcherConfigError("each file_watcher must be an object")
        wid = str(item.get("id") or "").strip()
        if not wid or not _ID_RE.match(wid):
            raise WatcherConfigError(f"invalid file_watcher id {wid!r}")
        if wid in seen_ids:
            raise WatcherConfigError(f"duplicate file_watcher id {wid!r}")
        seen_ids.add(wid)
        game = str(item.get("game") or "").strip()
        if not game:
            raise WatcherConfigError(f"file_watcher {wid!r} requires a non-empty game name")
        raw_fp = item.get("file_path")
        if not isinstance(raw_fp, str) or not raw_fp.strip():
            raise WatcherConfigError(f"file_watcher {wid!r} requires a non-empty file_path")
        fmt = str(item.get("format") or "").strip().lower()
        if fmt not in VALID_FORMATS:
            raise WatcherConfigError(f"file_watcher {wid!r} has unsupported format {fmt!r}")
        raw_rules = item.get("rules")
        if fmt in BULK_MAP_FORMATS:
            if raw_rules is not None and not isinstance(raw_rules, list):
                raise WatcherConfigError(f"file_watcher {wid!r} rules must be a list if provided")
            rules: tuple[FileWatchRule, ...] = ()
        else:
            if not isinstance(raw_rules, list) or not raw_rules:
                raise WatcherConfigError(f"file_watcher {wid!r} must have at least one rule")
            rules = tuple(_parse_watch_rule(r, fmt) for r in raw_rules)
        specs.append(
            FileWatchSpec(
                id=wid,
                game=game,
                file_path=Path(raw_fp.strip()),
                format=fmt,
                rules=rules,
            )
        )

    raw_scan_inst = data.get("scan_install_dirs", False)
    if not isinstance(raw_scan_inst, bool):
        raise WatcherConfigError("scan_install_dirs must be a boolean")

    return WatcherConfig(
        shadps4_dirs=shad_dirs,
        rpcs3_dirs=rpcs3_dirs,
        appid_dirs=appid_dirs,
        file_watchers=tuple(specs),
        scan_install_dirs=raw_scan_inst,
    )


def watchers_config_path(data_dir: Path) -> Path:
    return data_dir / "watchers.json"


def load_watcher_config(data_dir: Path) -> WatcherConfig:
    path = watchers_config_path(data_dir)
    if not path.is_file():
        return WatcherConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WatcherConfigError(f"could not read {path}: {exc}") from exc
    return parse_watcher_config(raw)


def save_watcher_config(data_dir: Path, config: WatcherConfig) -> Path:
    path = watchers_config_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": WATCHER_SCHEMA_VERSION,
        "shadps4_dirs": [str(p) for p in config.shadps4_dirs],
        "rpcs3_dirs": [str(p) for p in config.rpcs3_dirs],
        "appid_dirs": [str(p) for p in config.appid_dirs],
        "scan_install_dirs": bool(config.scan_install_dirs),
        "file_watchers": [
            {
                "id": spec.id,
                "game": spec.game,
                "file_path": str(spec.file_path),
                "format": spec.format,
                "rules": [
                    {
                        k: v
                        for k, v in {
                            "key": r.key,
                            "title": r.title,
                            "description": r.description,
                            "op": r.op,
                            "selector": r.selector,
                            "section": r.section,
                            "option": r.option,
                            "value": r.value,
                            "pattern": r.pattern,
                            "grade": r.grade,
                            "is_hidden": r.is_hidden,
                        }.items()
                        if v is not None and v is not False
                    }
                    for r in spec.rules
                ],
            }
            for spec in config.file_watchers
        ],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


# -- Pure declarative evaluation (Operation (b)) ------------------------------


def _lookup_json_path(obj: Any, selector: str) -> tuple[bool, Any]:
    cur = obj
    for part in selector.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return False, None
        else:
            return False, None
    return True, cur


def _eval_value_op(found: bool, actual: Any, rule: FileWatchRule) -> bool:
    if not found:
        return False
    if rule.op == "truthy":
        if isinstance(actual, str):
            return actual.strip().lower() not in ("", "0", "false", "no", "off", "none")
        return bool(actual)
    if rule.op == "equals":
        if isinstance(actual, str) and isinstance(rule.value, str):
            return actual.strip() == rule.value.strip()
        return actual == rule.value
    if rule.op == "gte":
        try:
            return float(actual) >= float(rule.value)
        except (TypeError, ValueError):
            return False
    if rule.op == "contains":
        if isinstance(actual, str):
            return str(rule.value) in actual
        if isinstance(actual, (list, tuple, set)):
            return rule.value in actual
        return False
    return False


def _parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return False


def _parse_flexible_timestamp(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        if val <= 0:
            return None
        if val > 10_000_000_000:
            val //= 1000
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if s.isdigit():
            return _parse_flexible_timestamp(int(s))
        try:
            return from_iso(s)
        except ValueError:
            return None
    return None


def _parse_optional_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _extract_progress_pair(lower_map: Mapping[str, Any]) -> tuple[float | None, float | None]:
    cur_val: float | None = None
    max_val: float | None = None
    for k in _CUR_PROGRESS_KEYS:
        if k in lower_map:
            cur_val = _parse_optional_float(lower_map[k])
            if cur_val is not None:
                break
    for k in _MAX_PROGRESS_KEYS:
        if k in lower_map:
            max_val = _parse_optional_float(lower_map[k])
            if max_val is not None:
                break
    if max_val is not None and max_val <= 0:
        max_val = None
    if cur_val is not None and cur_val < 0:
        cur_val = 0.0
    if max_val is None:
        return None, None
    return (cur_val if cur_val is not None else 0.0), max_val


def _is_static_schema_only_json(parsed: Any) -> bool:
    """Return True for static achievement schema lists (e.g. ``steam_settings/achievements.json``) that never hold player unlock state."""
    if not isinstance(parsed, list) or not parsed:
        return False
    schema_like = 0
    for entry in parsed:
        if not isinstance(entry, Mapping):
            return False
        low_keys = {str(k).lower() for k in entry}
        # If ANY entry carries an unlock-state or unlock-timestamp field, it's a real player state file!
        if any(k in low_keys for k in _EARNED_KEYS) or any(k in low_keys for k in _TIME_KEYS):
            return False
        if "displayname" in low_keys or "icongray" in low_keys or "icon_gray" in low_keys:
            schema_like += 1
    return schema_like > 0


def _eval_json_map(spec: FileWatchSpec, text: str) -> list[ImportedAchievement]:
    """Parse a generic JSON key->state mapping or list of achievement state objects."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return []
    if _is_static_schema_only_json(parsed):
        return []
    items: list[ImportedAchievement] = []

    def _add_entry(key: str, val: Any) -> None:
        clean_key = key.strip()
        if not clean_key:
            return
        title = clean_key
        desc: str | None = None
        achieved = False
        unlocked_at: datetime | None = None
        grade: str | None = None
        is_hidden = False
        prog_cur: float | None = None
        prog_max: float | None = None

        if isinstance(val, Mapping):
            lower_map = {str(k).lower(): v for k, v in val.items()}
            explicit_earned: bool | None = None
            for ek in _EARNED_KEYS:
                if ek in lower_map:
                    explicit_earned = _parse_bool_flag(lower_map[ek])
                    break
            for tk in _TIME_KEYS:
                if tk in lower_map:
                    unlocked_at = _parse_flexible_timestamp(lower_map[tk])
                    if unlocked_at is not None:
                        break
            prog_cur, prog_max = _extract_progress_pair(lower_map)
            if explicit_earned is not None:
                achieved = explicit_earned
            elif unlocked_at is not None:
                # Many local achievement files only record a non-zero unlock timestamp when earned
                achieved = True
            elif prog_cur is not None and prog_max is not None and prog_cur >= prog_max:
                achieved = True
            raw_title = lower_map.get("title") or lower_map.get("display_name") or lower_map.get("displayname")
            if isinstance(raw_title, str) and raw_title.strip():
                title = raw_title.strip()
            raw_desc = lower_map.get("description") or lower_map.get("desc")
            if isinstance(raw_desc, str) and raw_desc.strip():
                desc = raw_desc.strip()
            raw_grade = lower_map.get("grade")
            if isinstance(raw_grade, str) and raw_grade.strip().lower() in VALID_GRADES:
                grade = raw_grade.strip().lower()
            is_hidden = _parse_bool_flag(lower_map.get("hidden") or lower_map.get("is_hidden"))
        elif isinstance(val, (int, float)) and not isinstance(val, bool) and val > 1_000_000_000:
            achieved = True
            unlocked_at = _parse_flexible_timestamp(val)
        else:
            achieved = _parse_bool_flag(val)

        items.append(
            ImportedAchievement(
                key=clean_key,
                title=title,
                description=desc,
                achieved=achieved,
                unlocked_at=unlocked_at if achieved else None,
                payload={"watcher_id": spec.id, "format": "json_map"},
                platform="local",
                grade=grade,
                is_hidden=is_hidden,
                progress_current=prog_cur,
                progress_target=prog_max,
            )
        )

    if isinstance(parsed, Mapping):
        # Unwrap common {"achievements": {...} | [...]} container format (case-insensitive)
        if len(parsed) <= 3:
            for wrap_k, wrap_v in parsed.items():
                if str(wrap_k).lower() in ("achievements", "trophies", "items") and isinstance(
                    wrap_v, (Mapping, list)
                ):
                    parsed = wrap_v
                    break
    if isinstance(parsed, Mapping):
        for k, v in parsed.items():
            _add_entry(str(k), v)
    elif isinstance(parsed, list):
        for entry in parsed:
            if not isinstance(entry, Mapping):
                continue
            k = entry.get("key") or entry.get("name") or entry.get("id") or entry.get("apiname")
            if isinstance(k, str) and k.strip():
                _add_entry(k, entry)
    return items


def _eval_ini_map(spec: FileWatchSpec, text: str) -> list[ImportedAchievement]:
    """Parse a generic INI file storing achievement unlock flags and optional progress counters.

    Supports:
    - Per-achievement sections (``[ACH_KEY]`` with ``Achieved`` / ``Earned`` /
      ``HaveAchieved`` / ``Unlocked`` / ``State`` or a non-zero ``UnlockTime``
      and optional ``CurProgress`` / ``MaxProgress``).
    - Flat list sections (``[SteamAchievements]`` / ``[Achievements]`` / ``[Unlocked]``)
      with numeric list entries (``00000 = ACH_KEY``) OR key-value entries
      (``ACH_KEY = 1``, ``ACH_KEY = true``, or ``ACH_KEY = <unix_timestamp>``).
    """
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    # Preserve option name casing so flat `[Achievements]` keys like `DefeatBoss = 1` keep their exact case
    parser.optionxform = lambda opt: opt  # type: ignore[method-assign]
    try:
        parser.read_string(text.lstrip("\ufeff"))
    except configparser.Error:
        return []
    items: list[ImportedAchievement] = []
    seen_keys: set[str] = set()
    for section in parser.sections():
        raw_items = list(parser.items(section))
        sec_map = {k.lower(): v for k, v in raw_items}
        earned_val = None
        for ek in _EARNED_KEYS:
            if ek in sec_map:
                earned_val = sec_map[ek]
                break
        unlocked_at: datetime | None = None
        for tk in _TIME_KEYS:
            if tk in sec_map:
                unlocked_at = _parse_flexible_timestamp(sec_map[tk])
                if unlocked_at is not None:
                    break
        prog_cur, prog_max = _extract_progress_pair(sec_map)
        if earned_val is None and unlocked_at is None:
            if section.strip().lower() in (
                "achievements",
                "steamachievements",
                "unlocked",
                "achievement",
                "trophies",
            ):
                for raw_k, raw_v in raw_items:
                    k_clean = raw_k.strip()
                    v_clean = raw_v.strip()
                    if not k_clean or k_clean.lower() == "count":
                        continue
                    if k_clean.isdigit():
                        ach_key = v_clean
                        if ach_key and ach_key.casefold() not in seen_keys:
                            seen_keys.add(ach_key.casefold())
                            items.append(
                                ImportedAchievement(
                                    key=ach_key,
                                    title=ach_key,
                                    description=None,
                                    achieved=True,
                                    unlocked_at=None,
                                    payload={"watcher_id": spec.id, "format": "ini_map"},
                                    platform="local",
                                )
                            )
                    else:
                        # Flat `ACH_KEY = 1` / `ACH_KEY = true` / `ACH_KEY = <unix_ts>`
                        ts = _parse_flexible_timestamp(v_clean) if (v_clean.isdigit() and int(v_clean) > 1_000_000_000) else None
                        is_done = (ts is not None) or _parse_bool_flag(v_clean)
                        if k_clean.casefold() not in seen_keys:
                            seen_keys.add(k_clean.casefold())
                            items.append(
                                ImportedAchievement(
                                    key=k_clean,
                                    title=k_clean,
                                    description=None,
                                    achieved=is_done,
                                    unlocked_at=ts if is_done else None,
                                    payload={"watcher_id": spec.id, "format": "ini_map"},
                                    platform="local",
                                )
                            )
            continue
        if earned_val is not None:
            achieved = _parse_bool_flag(earned_val)
        else:
            achieved = unlocked_at is not None
        title = (sec_map.get("title") or sec_map.get("displayname") or section).strip() or section
        desc = (sec_map.get("description") or sec_map.get("desc") or "").strip() or None
        clean_sec = section.strip()
        seen_keys.add(clean_sec.casefold())
        items.append(
            ImportedAchievement(
                key=clean_sec,
                title=title,
                description=desc,
                achieved=achieved,
                unlocked_at=unlocked_at if achieved else None,
                payload={"watcher_id": spec.id, "format": "ini_map"},
                platform="local",
                progress_current=prog_cur,
                progress_target=prog_max,
            )
        )
    return items


def _eval_txt_lines(spec: FileWatchSpec, text: str) -> list[ImportedAchievement]:
    """Parse a simple one-key-per-line ``achievements.txt`` file.

    Accepts bare keys (``ACH_ONE``), ``KEY=1`` / ``KEY=0``, or ``KEY=<unix_timestamp>``.
    Blank lines and ``#`` / ``;`` comment lines are ignored.
    """
    items: list[ImportedAchievement] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        unlocked_at: datetime | None = None
        achieved = True
        if "=" in line:
            left, right = line.split("=", 1)
            key = left.strip()
            val = right.strip()
            if val.isdigit() and int(val) > 1_000_000_000:
                unlocked_at = _parse_flexible_timestamp(val)
                achieved = True
            else:
                achieved = _parse_bool_flag(val)
        else:
            key = line
        if not key or key.casefold() in seen:
            continue
        seen.add(key.casefold())
        items.append(
            ImportedAchievement(
                key=key,
                title=key,
                description=None,
                achieved=achieved,
                unlocked_at=unlocked_at if achieved else None,
                payload={"watcher_id": spec.id, "format": "txt_lines"},
                platform="local",
            )
        )
    return items


def _enrich_from_existing_catalog(
    conn: sqlite3.Connection, game_id: int, items: Sequence[ImportedAchievement]
) -> list[ImportedAchievement]:
    """Attach known titles/descriptions/grades/icons/rarity from any existing catalog for this game."""
    if not items:
        return []
    from .dedup import normalize_achievement_title

    by_key: dict[str, sqlite3.Row] = {}
    by_norm_key: dict[str, sqlite3.Row] = {}
    by_title: dict[str, sqlite3.Row] = {}
    for row in conn.execute(
        """
        SELECT key, title, description, grade, rarity_percent, icon_url, icon_locked_url, is_hidden
        FROM achievements
        WHERE game_id = ?
        ORDER BY CASE source WHEN 'platform_import' THEN 0 WHEN 'emulator' THEN 1 ELSE 2 END, id
        """,
        (game_id,),
    ):
        k = str(row["key"]).casefold()
        if k not in by_key:
            by_key[k] = row
        nk = _NORM_KEY_RE.sub("", k)
        if nk and nk not in by_norm_key:
            by_norm_key[nk] = row
        nt = normalize_achievement_title(str(row["title"] or ""))
        if nt and nt not in by_title:
            by_title[nt] = row

    enriched: list[ImportedAchievement] = []
    for item in items:
        ref = by_key.get(item.key.casefold())
        if ref is None:
            nk = _NORM_KEY_RE.sub("", item.key.casefold())
            if nk:
                ref = by_norm_key.get(nk)
        if ref is None:
            nt = normalize_achievement_title(item.title or item.key)
            if nt:
                ref = by_title.get(nt)
        if ref is None:
            enriched.append(item)
            continue
        enriched.append(
            ImportedAchievement(
                key=item.key,
                title=ref["title"] if item.title == item.key and ref["title"] else item.title,
                description=item.description or ref["description"],
                achieved=item.achieved,
                unlocked_at=item.unlocked_at,
                payload=item.payload,
                platform=item.platform,
                grade=item.grade or ref["grade"],
                icon_url=item.icon_url or ref["icon_url"],
                icon_locked_url=item.icon_locked_url or ref["icon_locked_url"],
                is_hidden=bool(item.is_hidden or ref["is_hidden"]),
                rarity_percent=item.rarity_percent if item.rarity_percent is not None else ref["rarity_percent"],
                progress_current=item.progress_current,
                progress_target=item.progress_target,
                progress_unit=item.progress_unit,
            )
        )
    return enriched


def _copy_cached_catalog_icons(conn: sqlite3.Connection, game_id: int) -> None:
    """Reuse already-cached local icon_path/icon_locked_path from catalog rows for game_connector rows."""
    catalog_icons: dict[str, tuple[str | None, str | None]] = {}
    for row in conn.execute(
        """
        SELECT key, icon_path, icon_locked_path
        FROM achievements
        WHERE game_id = ? AND source IN ('platform_import', 'emulator')
          AND (icon_path IS NOT NULL OR icon_locked_path IS NOT NULL)
        ORDER BY CASE source WHEN 'platform_import' THEN 0 ELSE 1 END, id
        """,
        (game_id,),
    ):
        k = str(row["key"]).casefold()
        if k not in catalog_icons:
            catalog_icons[k] = (row["icon_path"], row["icon_locked_path"])
    if not catalog_icons:
        return
    updates: list[tuple[str | None, str | None, int]] = []
    for crow in conn.execute(
        """
        SELECT id, key, icon_path, icon_locked_path
        FROM achievements
        WHERE game_id = ? AND source = 'game_connector'
          AND (icon_path IS NULL OR icon_locked_path IS NULL)
        """,
        (game_id,),
    ):
        ref = catalog_icons.get(str(crow["key"]).casefold())
        if not ref:
            continue
        new_ip = crow["icon_path"] or ref[0]
        new_lp = crow["icon_locked_path"] or ref[1]
        if new_ip != crow["icon_path"] or new_lp != crow["icon_locked_path"]:
            updates.append((new_ip, new_lp, int(crow["id"])))
    if updates:
        with conn:
            conn.executemany(
                "UPDATE achievements SET icon_path = ?, icon_locked_path = ? WHERE id = ?",
                updates,
            )


_ACHIEVEMENT_FILENAMES: dict[str, str] = {
    "achievements.json": "json_map",
    "achievement.json": "json_map",
    "achievements.ini": "ini_map",
    "achievement.ini": "ini_map",
    "achievements.txt": "txt_lines",
    "achievement.txt": "txt_lines",
}
_INSTALL_SUBDIR_HINTS: tuple[str, ...] = (
    "",
    "stats",
    "settings",
    "saves",
    "save",
    "local",
    "remote",
    "user",
    "profile",
    "storage",
    "steam_settings",
    "steamdata",
)


def _find_achievement_file_in_dir(base_dir: Path, *, max_depth: int = 2) -> tuple[Path, str] | None:
    """Locate an ``achievements.(json|ini|txt)`` file inside ``base_dir`` up to ``max_depth``."""
    # Check prioritized generic subfolders first (fast O(1) stat calls)
    for sub in _INSTALL_SUBDIR_HINTS:
        target_dir = base_dir / sub if sub else base_dir
        try:
            if not target_dir.is_dir():
                continue
            entries = sorted(target_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for ent in entries:
            fmt = _ACHIEVEMENT_FILENAMES.get(ent.name.lower())
            if fmt and ent.is_file():
                return ent, fmt
    if max_depth <= 1:
        return None
    # Check any remaining immediate subdirectories (depth 1 -> file at depth 2)
    try:
        subdirs = sorted(
            (p for p in base_dir.iterdir() if p.is_dir() and p.name.lower() not in _INSTALL_SUBDIR_HINTS),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        return None
    for sd in subdirs[:32]:
        try:
            for ent in sorted(sd.iterdir(), key=lambda p: p.name.lower()):
                fmt = _ACHIEVEMENT_FILENAMES.get(ent.name.lower())
                if fmt and ent.is_file():
                    return ent, fmt
        except OSError:
            continue
    return None


def discover_appid_achievement_files(roots: Sequence[Path]) -> list[tuple[str, Path, str]]:
    """Find ``<root>/<numeric_appid>/.../achievements.(json|ini|txt)`` files inside user-selected folders."""
    found: list[tuple[str, Path, str]] = []
    seen: set[str] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            children = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if not child.name.isdigit():
                continue
            try:
                if not child.is_dir():
                    continue
            except OSError:
                continue
            appid = child.name
            hit = _find_achievement_file_in_dir(child, max_depth=2)
            if hit is None:
                continue
            cand, fmt = hit
            try:
                key = str(cand.resolve()).casefold()
            except OSError:
                continue
            if key not in seen:
                seen.add(key)
                found.append((appid, cand, fmt))
    return found


def discover_install_dir_achievement_files(
    conn: sqlite3.Connection,
    *,
    game_ids: Sequence[int] | None = None,
) -> list[tuple[int, str, Path, str]]:
    """Find local ``achievements.(json|ini|txt)`` files inside registered games' own install directories."""
    sql = """
        SELECT DISTINCT g.id, g.name, ge.install_dir
        FROM games g
        JOIN game_executables ge ON ge.game_id = g.id
        WHERE g.category = 'game'
          AND ge.excluded = 0
          AND ge.install_dir IS NOT NULL
          AND trim(ge.install_dir) != ''
    """
    params: list[Any] = []
    if game_ids is not None:
        ids = [int(x) for x in dict.fromkeys(game_ids)]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        sql += f" AND g.id IN ({placeholders})"
        params.extend(ids)
    sql += " ORDER BY g.id"

    found: list[tuple[int, str, Path, str]] = []
    seen: set[str] = set()
    for row in conn.execute(sql, params).fetchall():
        raw_dir = str(row["install_dir"] or "").strip()
        if not raw_dir or raw_dir.startswith("{DRIVE}:"):
            continue
        base = Path(raw_dir)
        hit = _find_achievement_file_in_dir(base, max_depth=2)
        if hit is None:
            # Handle nested archive layouts like Games/<Title>/<Title>/SteamData/achievements.json
            try:
                for child in sorted(base.iterdir(), key=lambda p: p.name.lower())[:12]:
                    if child.is_dir() and not child.name.startswith("."):
                        hit = _find_achievement_file_in_dir(child, max_depth=2)
                        if hit is not None:
                            break
            except OSError:
                pass
        if hit is None:
            continue
        cand, fmt = hit
        try:
            key = str(cand.resolve()).casefold()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            found.append((int(row["id"]), str(row["name"]), cand, fmt))
    return found


_AUTO_SCAN_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "temp",
        "tmp",
        "cache",
        "caches",
        "code cache",
        "gpucache",
        "shader cache",
        "crashdumps",
        "crashreports",
        "microsoft",
        "windows",
        "packages",
        "programs",
        "google",
        "mozilla",
        "braveSoftware".lower(),
        "opera software",
        "discord",
        "spotify",
        "slack",
        "zoom",
        "npm-cache",
        "pip",
        "node_modules",
        ".git",
        "python",
        "jetbrains",
        "vscode",
        "code",
        "nvidia",
        "nvidia corporation",
        "amd",
        "intel",
        "d3dscache",
        "adobe",
        "epicgameslauncher",
        "battle.net",
        "ubisoft game launcher",
        "achievementtracker",
    }
)


def default_achievement_search_roots() -> list[Path]:
    """Return standard OS user-data roots for generic structural achievement folder discovery."""
    cands: list[Path] = []
    for env_key in ("APPDATA", "LOCALAPPDATA", "PROGRAMDATA"):
        val = os.environ.get(env_key)
        if val:
            cands.append(Path(val))
    pub = os.environ.get("PUBLIC")
    if pub:
        cands.append(Path(pub) / "Documents")
    home = Path.home()
    cands.append(home / "AppData" / "LocalLow")
    cands.append(home / "Documents")
    cands.append(home / "Saved Games")
    out: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        try:
            if not p.is_dir():
                continue
            key = str(p.resolve()).casefold()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _walk_for_appid_parents(
    root: Path,
    target_appids: set[str],
    *,
    max_depth: int = 3,
    allow_any_appid: bool = False,
) -> dict[Path, list[tuple[str, Path, str]]]:
    """Generically find parent folders containing ``<appid>/.../achievements.(json|ini|txt)``."""
    found_parents: dict[Path, list[tuple[str, Path, str]]] = {}

    def _visit(cur: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            children = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for child in children:
            try:
                if not child.is_dir() or child.is_symlink():
                    continue
            except OSError:
                continue
            cname = child.name
            is_numeric_appid = cname.isdigit() and (
                (target_appids and cname in target_appids)
                or (allow_any_appid and 3 <= len(cname) <= 9)
                or (not target_appids and 3 <= len(cname) <= 9)
            )
            if is_numeric_appid:
                hit = _find_achievement_file_in_dir(child, max_depth=2)
                if hit is not None:
                    fpath, fmt = hit
                    found_parents.setdefault(cur, []).append((cname, fpath, fmt))
                continue
            if depth < max_depth and cname.lower() not in _AUTO_SCAN_SKIP_DIRS and not cname.startswith("."):
                _visit(child, depth + 1)

    _visit(root, 0)
    return found_parents


def auto_discover_appid_directories(
    conn: sqlite3.Connection,
    *,
    search_roots: Sequence[Path] | None = None,
    include_unlinked: bool = False,
) -> list[tuple[Path, int]]:
    """Discover parent folders containing ``<steam_appid>/achievements.(json|ini|txt)``.

    Uses purely structural matching (numeric AppID subfolder with a standard
    ``achievements.json`` / ``.ini`` / ``.txt`` file inside) — zero hardcoded
    third-party tool names or paths. When ``include_unlinked=True`` (or when no
    Steam AppIDs are linked yet), also discovers numeric AppID save folders for
    games not yet linked to Steam. Returns ``[(parent_dir, matched_game_count)]``.
    """
    target_appids = {
        str(r[0]).strip()
        for r in conn.execute(
            "SELECT DISTINCT external_id FROM game_external_ids WHERE lower(platform) = 'steam'"
        ).fetchall()
        if str(r[0] or "").strip().isdigit()
    }
    if not target_appids and not include_unlinked:
        return []
    roots = list(search_roots) if search_roots is not None else default_achievement_search_roots()
    agg: dict[str, tuple[Path, set[str]]] = {}
    for root in roots:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        for parent, hits in _walk_for_appid_parents(
            root, target_appids, max_depth=3, allow_any_appid=include_unlinked
        ).items():
            try:
                norm_key = str(parent.resolve()).casefold()
            except OSError:
                norm_key = str(parent).casefold()
            entry = agg.get(norm_key)
            if entry is None:
                entry = (parent.resolve(), set())
                agg[norm_key] = entry
            for appid, _fp, _fmt in hits:
                entry[1].add(appid)
    results = [(p, len(appids)) for p, appids in agg.values() if appids]
    results.sort(key=lambda pair: (-pair[1], str(pair[0]).casefold()))
    return results


def find_achievement_files_for_game(
    conn: sqlite3.Connection,
    game_id: int,
    *,
    search_roots: Sequence[Path] | None = None,
) -> list[tuple[Path, str]]:
    """Auto-search for local achievement files belonging to ``game_id`` (install_dir + standard roots)."""
    found: list[tuple[Path, str]] = []
    seen: set[str] = set()

    def _add(p: Path, fmt: str) -> None:
        try:
            key = str(p.resolve()).casefold()
        except OSError:
            key = str(p).casefold()
        if key not in seen:
            seen.add(key)
            found.append((p.resolve(), fmt))

    # 1. Check the game's own registered install_dir(s)
    for _gid, _gname, fpath, fmt in discover_install_dir_achievement_files(conn, game_ids=[game_id]):
        _add(fpath, fmt)

    # 2. Check standard OS user-data roots for this game's Steam AppID
    appids = {
        str(r[0]).strip()
        for r in conn.execute(
            "SELECT external_id FROM game_external_ids WHERE game_id = ? AND lower(platform) = 'steam'",
            (game_id,),
        ).fetchall()
        if str(r[0] or "").strip().isdigit()
    }
    if appids:
        roots = list(search_roots) if search_roots is not None else default_achievement_search_roots()
        for root in roots:
            try:
                if not root.is_dir():
                    continue
            except OSError:
                continue
            for _parent, hits in _walk_for_appid_parents(root, appids, max_depth=3).items():
                for _aid, fpath, fmt in hits:
                    _add(fpath, fmt)
    return found


@dataclass(frozen=True)
class DiscoveredAchievementFile:
    file_path: Path
    format: str
    appid_hint: str | None
    appid_parent: Path | None
    folder_hint: str
    matched_game_id: int | None
    matched_game_name: str | None
    match_reason: str | None
    entries_total: int
    unlocked_count: int
    modified_at: str | None


_GENERIC_SAVE_PARENTS: frozenset[str] = frozenset(
    {
        "stats",
        "settings",
        "saves",
        "save",
        "savedata",
        "local",
        "remote",
        "user",
        "profile",
        "storage",
        "steam_settings",
        "steamdata",
        "appdata",
        "roaming",
        "localappdata",
        "locallow",
        "programdata",
        "documents",
        "my games",
        "saved games",
        "public",
        "users",
        "games",
        "pc games",
        "game",
        "bin",
        "win64",
        "x64",
        "binaries",
    }
)
_GAME_ASSET_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "content",
        "movies",
        "movie",
        "video",
        "videos",
        "audio",
        "sound",
        "sounds",
        "music",
        "textures",
        "meshes",
        "models",
        "shaders",
        "paks",
        "pak",
        "assets",
        "resources",
        "localization",
        "locales",
        "logs",
        "crashdumps",
        "__pycache__",
        ".git",
        "node_modules",
    }
)
_TXT_KEY_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{1,95}(?:\s*=\s*\S+)?$")


def _norm_folder_match_key(name: str) -> str:
    return _NORM_KEY_RE.sub("", name.strip().casefold())


def scan_device_achievement_files(
    conn: sqlite3.Connection,
    *,
    search_roots: Sequence[Path] | None = None,
    extra_game_folders: Sequence[Path] = (),
    max_depth: int = 5,
    max_dirs: int = 18000,
) -> list[DiscoveredAchievementFile]:
    """Read-only scan across standard Windows user-data roots and game folders for ALL achievement files.

    Strictly read-only and purely structural (matches generic ``achievements.(json|ini|txt)``
    filenames with zero hardcoded third-party tool names or paths). Automatically matches files
    by Steam AppID folder, game install folder, or parent folder name, and ALSO surfaces any
    unmatched files (such as co-op ``480`` or unlinked AppIDs) with their unlocked counts so the
    user can link them in 1 click.
    """
    from .registry import normalize_path

    # 1. Build lookup indices from current library
    appid_to_game: dict[str, tuple[int, str]] = {}
    for row in conn.execute(
        """
        SELECT e.external_id, g.id, g.name
        FROM game_external_ids e
        JOIN games g ON g.id = e.game_id
        WHERE lower(e.platform) = 'steam' AND g.category = 'game' AND g.hidden = 0
        """
    ):
        aid = str(row["external_id"] or "").strip()
        if aid.isdigit() and aid != "480":
            appid_to_game[aid] = (int(row["id"]), str(row["name"]))

    install_dirs: list[tuple[str, int, str]] = []
    seen_install_roots: set[str] = set()
    install_root_paths: list[Path] = []
    for row in conn.execute(
        """
        SELECT DISTINCT g.id, g.name, ge.install_dir
        FROM games g
        JOIN game_executables ge ON ge.game_id = g.id
        WHERE g.category = 'game' AND g.hidden = 0 AND ge.excluded = 0
          AND ge.install_dir IS NOT NULL AND trim(ge.install_dir) != ''
        """
    ):
        raw_dir = str(row["install_dir"] or "").strip()
        if not raw_dir or raw_dir.startswith("{DRIVE}:"):
            continue
        p = Path(raw_dir)
        norm = normalize_path(raw_dir)
        if norm:
            install_dirs.append((norm, int(row["id"]), str(row["name"])))
            if norm not in seen_install_roots:
                seen_install_roots.add(norm)
                install_root_paths.append(p)
    install_dirs.sort(key=lambda t: len(t[0]), reverse=True)

    game_name_norm: dict[str, tuple[int, str]] = {}
    for row in conn.execute("SELECT id, name FROM games WHERE category = 'game' AND hidden = 0"):
        gid, gname = int(row["id"]), str(row["name"])
        nk = _norm_folder_match_key(gname)
        if len(nk) >= 4:
            game_name_norm.setdefault(nk, (gid, gname))
    for row in conn.execute(
        """
        SELECT a.game_id, g.name, a.alias
        FROM game_aliases a
        JOIN games g ON g.id = a.game_id
        WHERE g.category = 'game' AND g.hidden = 0
        """
    ):
        nk = _norm_folder_match_key(str(row["alias"] or ""))
        if len(nk) >= 4:
            game_name_norm.setdefault(nk, (int(row["game_id"]), str(row["name"])))

    # 2. Collect candidate files (bounded depth + dir budget)
    raw_hits: list[tuple[Path, str]] = []
    seen_files: set[str] = set()
    dirs_visited = 0

    def _walk(base: Path, *, limit_depth: int, skip_names: frozenset[str]) -> None:
        nonlocal dirs_visited
        try:
            if not base.is_dir():
                return
        except OSError:
            return
        stack: list[tuple[Path, int]] = [(base, 0)]
        while stack and dirs_visited < max_dirs:
            cur, depth = stack.pop()
            dirs_visited += 1
            try:
                entries = list(cur.iterdir())
            except OSError:
                continue
            for ent in entries:
                try:
                    if ent.is_symlink():
                        continue
                    if ent.is_file():
                        fmt = _ACHIEVEMENT_FILENAMES.get(ent.name.lower())
                        if not fmt:
                            continue
                        try:
                            if ent.stat().st_size > MAX_WATCH_FILE_BYTES:
                                continue
                            rk = str(ent.resolve()).casefold()
                        except OSError:
                            continue
                        if rk not in seen_files:
                            seen_files.add(rk)
                            raw_hits.append((ent.resolve(), fmt))
                    elif ent.is_dir() and depth < limit_depth:
                        low = ent.name.lower()
                        if not low.startswith(".") and low not in skip_names:
                            stack.append((ent, depth + 1))
                except OSError:
                    continue

    roots = list(search_roots) if search_roots is not None else default_achievement_search_roots()
    for r in roots:
        _walk(r, limit_depth=max_depth, skip_names=_AUTO_SCAN_SKIP_DIRS)

    game_scan_dirs: list[Path] = list(install_root_paths)
    for gf in extra_game_folders:
        try:
            if gf.is_dir():
                game_scan_dirs.append(gf)
        except OSError:
            continue
    for gd in game_scan_dirs:
        _walk(gd, limit_depth=4, skip_names=_AUTO_SCAN_SKIP_DIRS | _GAME_ASSET_SKIP_DIRS)

    # 3. Classify & preview each found file read-only
    results: list[DiscoveredAchievementFile] = []
    for fpath, fmt in raw_hits:
        try:
            st = fpath.stat()
            content = fpath.read_bytes()
            mod_iso = to_iso(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc))
        except OSError:
            continue

        # Guard against unrelated plain-text notes named achievement.txt in Documents
        if fmt == "txt_lines":
            text_lines = [
                ln.strip()
                for ln in _decode_text_bytes(content).splitlines()
                if ln.strip() and not ln.strip().startswith(("#", ";"))
            ]
            if not text_lines or not all(_TXT_KEY_LINE_RE.match(ln) for ln in text_lines[:10]):
                continue

        spec = FileWatchSpec(id="scan_preview", game="_preview", file_path=fpath, format=fmt)
        items = evaluate_file_watch_spec(spec, content)
        entries_total = len(items)
        unlocked_count = sum(1 for it in items if it.achieved)

        # Look up to 3 parent dirs for a numeric AppID folder (e.g. <parent>/2622380/stats/achievements.json)
        appid_hint: str | None = None
        appid_parent: Path | None = None
        parents = list(fpath.parents)[:4]
        for p in parents[:3]:
            if p.name.isdigit() and 3 <= len(p.name) <= 9:
                appid_hint = p.name
                appid_parent = p.parent
                break

        # Skip totally empty/unrecognized files unless inside a numeric AppID folder
        if entries_total == 0 and appid_hint is None:
            continue

        matched_gid: int | None = None
        matched_gname: str | None = None
        match_reason: str | None = None

        if appid_hint and appid_hint in appid_to_game:
            matched_gid, matched_gname = appid_to_game[appid_hint]
            match_reason = "steam_appid"

        if matched_gid is None:
            norm_f = normalize_path(str(fpath))
            for norm_id, gid, gname in install_dirs:
                if norm_f.startswith(norm_id + "/"):
                    matched_gid, matched_gname = gid, gname
                    match_reason = "install_dir"
                    break

        if matched_gid is None:
            for p in parents[:3]:
                low_p = p.name.strip().lower()
                if not low_p or low_p in _GENERIC_SAVE_PARENTS or p.name.isdigit():
                    continue
                nk = _norm_folder_match_key(p.name)
                if nk in game_name_norm:
                    matched_gid, matched_gname = game_name_norm[nk]
                    match_reason = "folder_name"
                    break

        if appid_hint:
            folder_hint = f"AppID {appid_hint}" + (" (Co-op / Spacewar)" if appid_hint == "480" else "")
        else:
            named_parent = next(
                (p.name for p in parents[:3] if p.name and p.name.lower() not in _GENERIC_SAVE_PARENTS),
                fpath.parent.name,
            )
            folder_hint = named_parent or fpath.parent.name

        results.append(
            DiscoveredAchievementFile(
                file_path=fpath,
                format=fmt,
                appid_hint=appid_hint,
                appid_parent=appid_parent,
                folder_hint=folder_hint,
                matched_game_id=matched_gid,
                matched_game_name=matched_gname,
                match_reason=match_reason,
                entries_total=entries_total,
                unlocked_count=unlocked_count,
                modified_at=mod_iso,
            )
        )

    results.sort(
        key=lambda r: (
            0 if r.matched_game_id is not None else 1,
            -r.unlocked_count,
            -(0 if not r.modified_at else int(from_iso(r.modified_at).timestamp())),
            str(r.file_path).casefold(),
        )
    )
    return results


def _create_topmost_dialog_owner() -> int:
    """Create a tiny hidden ``WS_EX_TOPMOST`` owner window so native dialogs open on top of the browser."""
    user32 = ctypes.windll.user32
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    # WS_EX_TOPMOST (0x00000008) | WS_EX_TOOLWINDOW (0x00000080)
    # Place at center of primary screen so owned modal dialogs open visibly on screen
    cx = max(100, int(user32.GetSystemMetrics(0) or 1280) // 2)
    cy = max(100, int(user32.GetSystemMetrics(1) or 720) // 2)
    hwnd = user32.CreateWindowExW(
        0x00000088,
        "STATIC",
        "",
        0,
        cx,
        cy,
        1,
        1,
        0,
        0,
        0,
        0,
    )
    if hwnd:
        # HWND_TOPMOST = -1; SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE = 0x0013
        user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0013)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    return int(hwnd or 0)


def _destroy_dialog_owner(hwnd: int) -> None:
    if hwnd:
        try:
            user32 = ctypes.windll.user32
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.DestroyWindow.restype = wintypes.BOOL
            user32.DestroyWindow(wintypes.HWND(hwnd))
        except Exception:
            pass


def browse_achievement_file_dialog(
    *,
    title: str = "Select local achievement file",
    initial_dir: Path | None = None,
) -> Path | None:
    """Open a native Windows file-open dialog (pure stdlib ``comdlg32.dll``) for ``.json/.ini/.txt``."""
    if sys.platform != "win32" or "PYTEST_CURRENT_TEST" in os.environ:
        return None

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", wintypes.LPVOID),
            ("lpTemplateName", wintypes.LPCWSTR),
            ("pvReserved", wintypes.LPVOID),
            ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    comdlg32 = ctypes.windll.comdlg32
    comdlg32.GetOpenFileNameW.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
    comdlg32.GetOpenFileNameW.restype = wintypes.BOOL

    owner = _create_topmost_dialog_owner()
    try:
        buf = ctypes.create_unicode_buffer(4096)
        filt = "Achievement Files (*.json;*.ini;*.txt)\0*.json;*.ini;*.txt\0All Files (*.*)\0*.*\0\0"
        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        if owner:
            ofn.hwndOwner = wintypes.HWND(owner)
        ofn.lpstrFilter = filt
        ofn.nFilterIndex = 1
        ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
        ofn.nMaxFile = len(buf)
        ofn.lpstrTitle = title
        if initial_dir is not None and initial_dir.is_dir():
            ofn.lpstrInitialDir = str(initial_dir)
        # OFN_FILEMUSTEXIST (0x1000) | OFN_PATHMUSTEXIST (0x0800) | OFN_NOCHANGEDIR (0x0008)
        ofn.Flags = 0x00001808

        if comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
            picked = buf.value.strip()
            if picked:
                return Path(picked)
        return None
    finally:
        _destroy_dialog_owner(owner)


def browse_folder_dialog(*, title: str = "Select folder") -> Path | None:
    """Open a native Windows folder picker via stdlib ``ctypes`` (``shell32.dll``) — zero deps."""
    if sys.platform != "win32" or "PYTEST_CURRENT_TEST" in os.environ:
        return None

    class BROWSEINFOW(ctypes.Structure):
        _fields_ = [
            ("hwndOwner", wintypes.HWND),
            ("pidlRoot", ctypes.c_void_p),
            ("pszDisplayName", wintypes.LPWSTR),
            ("lpszTitle", wintypes.LPCWSTR),
            ("ulFlags", wintypes.UINT),
            ("lpfn", ctypes.c_void_p),
            ("lParam", wintypes.LPARAM),
            ("iImage", ctypes.c_int),
        ]

    BFFCALLBACK = ctypes.WINFUNCTYPE(
        ctypes.c_int, wintypes.HWND, wintypes.UINT, wintypes.LPARAM, wintypes.LPARAM
    )
    user32 = ctypes.windll.user32

    def _on_browse_event(hwnd: int, msg: int, _lp: int, _data: int) -> int:
        # BFFM_INITIALIZED = 1 -> force dialog to front and topmost on screen
        if msg == 1 and hwnd:
            try:
                user32.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(-1), 0, 0, 0, 0, 0x0043)
                user32.BringWindowToTop(wintypes.HWND(hwnd))
                user32.SetForegroundWindow(wintypes.HWND(hwnd))
            except Exception:
                pass
        return 0

    cb = BFFCALLBACK(_on_browse_event)
    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    ole32.CoInitialize(None)
    owner = _create_topmost_dialog_owner()
    try:
        disp = ctypes.create_unicode_buffer(1024)
        bi = BROWSEINFOW()
        if owner:
            bi.hwndOwner = wintypes.HWND(owner)
        bi.pszDisplayName = ctypes.cast(disp, wintypes.LPWSTR)
        bi.lpszTitle = title
        # BIF_RETURNONLYFSDIRS (0x0001) | BIF_NEWDIALOGSTYLE (0x0040)
        bi.ulFlags = 0x00000041
        bi.lpfn = ctypes.cast(cb, ctypes.c_void_p)
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
        if not pidl:
            return None
        try:
            path_buf = ctypes.create_unicode_buffer(4096)
            if shell32.SHGetPathFromIDListW(pidl, path_buf):
                val = path_buf.value.strip()
                if val:
                    return Path(val)
        finally:
            ole32.CoTaskMemFree(pidl)
        return None
    finally:
        _destroy_dialog_owner(owner)
        ole32.CoUninitialize()


def sync_install_dir_achievements(
    conn: sqlite3.Connection,
    *,
    game_ids: Sequence[int] | None = None,
    clock: Clock = utc_now,
) -> list[tuple[int, str, ImportRecordSummary]]:
    """Scan registered games' own install folders for local achievement files and sync them."""
    results: list[tuple[int, str, ImportRecordSummary]] = []
    for gid, gname, fpath, fmt in discover_install_dir_achievement_files(conn, game_ids=game_ids):
        spec = FileWatchSpec(id=f"install_{gid}", game=gname, file_path=fpath, format=fmt)
        synced = sync_file_watch_spec(conn, spec, clock=clock)
        if synced is not None:
            results.append(synced)
    return results


def link_local_steam_appids(
    conn: sqlite3.Connection,
    *,
    clock: Clock = utc_now,
) -> int:
    """Offline-link Steam AppIDs from local ``steam_appid.txt`` / ``.ini`` files inside game folders."""
    from .discovery import _read_local_steam_appid
    from .registry import RegistryError, set_external_id

    linked_gids = {
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT game_id FROM game_external_ids WHERE lower(platform) = 'steam'"
        )
    }
    rows = conn.execute(
        """
        SELECT g.id, ge.install_dir, ge.exe_path
        FROM games g
        JOIN game_executables ge ON ge.game_id = g.id
        WHERE g.category = 'game'
          AND g.hidden = 0
          AND g.disable_auto_match = 0
          AND ge.excluded = 0
        ORDER BY g.id, ge.id
        """
    ).fetchall()
    added = 0
    seen_gids: set[int] = set(linked_gids)
    for row in rows:
        gid = int(row["id"])
        if gid in seen_gids:
            continue
        raw_dir = str(row["install_dir"] or "").strip()
        raw_exe = str(row["exe_path"] or "").strip()
        if raw_dir.startswith("{DRIVE}:") or raw_exe.startswith("{DRIVE}:"):
            continue
        idir = Path(raw_dir) if raw_dir else None
        epath = Path(raw_exe) if raw_exe else None
        base_dir = idir or (epath.parent if epath else None)
        if base_dir is None:
            continue
        try:
            if not base_dir.is_dir():
                continue
        except OSError:
            continue
        aid = _read_local_steam_appid(base_dir, epath)
        if not aid:
            continue
        try:
            set_external_id(conn, gid, "steam", aid, clock=clock)
            seen_gids.add(gid)
            added += 1
        except RegistryError:
            continue
    return added


def sync_appid_directory(
    conn: sqlite3.Connection,
    root: Path,
    *,
    clock: Clock = utc_now,
    link_local: bool = True,
) -> list[tuple[int, str, str, ImportRecordSummary]]:
    """Match numeric AppID subfolders under ``root`` to registered Steam-linked games and sync."""
    if link_local:
        link_local_steam_appids(conn, clock=clock)
    appid_to_game: dict[str, tuple[int, str]] = {}
    for row in conn.execute(
        """
        SELECT e.external_id, g.id, g.name
        FROM game_external_ids e
        JOIN games g ON g.id = e.game_id
        WHERE lower(e.platform) = 'steam'
        """
    ):
        appid_to_game[str(row["external_id"]).strip()] = (int(row["id"]), str(row["name"]))

    results: list[tuple[int, str, str, ImportRecordSummary]] = []
    for appid, fpath, fmt in discover_appid_achievement_files([root]):
        match = appid_to_game.get(appid)
        if match is None:
            continue
        _gid, gname = match
        spec = FileWatchSpec(id=f"appid_{appid}", game=gname, file_path=fpath, format=fmt)
        synced = sync_file_watch_spec(conn, spec, clock=clock)
        if synced is not None:
            gid, name, summary = synced
            results.append((gid, name, appid, summary))
    return results


def sync_file_watch_spec(
    conn: sqlite3.Connection,
    spec: FileWatchSpec,
    *,
    clock: Clock = utc_now,
) -> tuple[int, str, ImportRecordSummary] | None:
    """Read, evaluate, catalog-enrich, and record one declarative file watcher."""
    game = find_game(conn, spec.game)
    if game is None:
        return None
    try:
        if spec.file_path.stat().st_size > MAX_WATCH_FILE_BYTES:
            return None
        content = spec.file_path.read_bytes()
    except OSError:
        return None
    items = evaluate_file_watch_spec(spec, content)
    if not items:
        return None
    if spec.format in BULK_MAP_FORMATS:
        items = _enrich_from_existing_catalog(conn, game.id, items)
    summary = record_imported_achievements(
        conn,
        game_id=game.id,
        items=items,
        source="game_connector",
        origin="connector",
        verification_level="connector_reported",
        adapter_id=f"watcher_{spec.id}",
        clock=clock,
    )
    if spec.format in BULK_MAP_FORMATS:
        _copy_cached_catalog_icons(conn, game.id)
    # If the player has an active Replay Run on this game, mirror fresh unlocks (timestamp >= run start)
    try:
        from .runs import record_active_run_unlocks_by_keys

        fresh = [
            (it.key, to_iso(it.unlocked_at) if it.unlocked_at is not None else None)
            for it in items
            if it.achieved
        ]
        if fresh:
            record_active_run_unlocks_by_keys(conn, game.id, fresh, clock=clock)
    except sqlite3.Error:
        pass
    return game.id, game.name, summary


def evaluate_file_watch_spec(spec: FileWatchSpec, content: bytes) -> list[ImportedAchievement]:
    """Pure declarative evaluation of a watched file's raw bytes against ``spec``."""
    if len(content) > MAX_WATCH_FILE_BYTES:
        return []
    text = _decode_text_bytes(content)
    if spec.format == "json_map":
        return _eval_json_map(spec, text)
    if spec.format == "ini_map":
        return _eval_ini_map(spec, text)
    if spec.format == "txt_lines":
        return _eval_txt_lines(spec, text)
    items: list[ImportedAchievement] = []

    if spec.format == "json":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return []
        for r in spec.rules:
            assert r.selector is not None
            found, val = _lookup_json_path(parsed, r.selector)
            achieved = _eval_value_op(found, val, r)
            items.append(
                ImportedAchievement(
                    key=r.key,
                    title=r.title,
                    description=r.description,
                    achieved=achieved,
                    payload={"watcher_id": spec.id, "format": "json", "selector": r.selector},
                    platform="local",
                    grade=r.grade,
                    is_hidden=r.is_hidden,
                )
            )
        return items

    if spec.format == "ini":
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            parser.read_string(text)
        except configparser.Error:
            return []
        for r in spec.rules:
            assert r.section is not None and r.option is not None
            found = parser.has_option(r.section, r.option)
            val = parser.get(r.section, r.option) if found else None
            achieved = _eval_value_op(found, val, r)
            items.append(
                ImportedAchievement(
                    key=r.key,
                    title=r.title,
                    description=r.description,
                    achieved=achieved,
                    payload={
                        "watcher_id": spec.id,
                        "format": "ini",
                        "section": r.section,
                        "option": r.option,
                    },
                    platform="local",
                    grade=r.grade,
                    is_hidden=r.is_hidden,
                )
            )
        return items

    # text_log: scan line-by-line defensively
    lines = text.splitlines()
    for r in spec.rules:
        pat = r.pattern or ""
        achieved = False
        if r.op == "contains":
            achieved = any(pat in line for line in lines)
        elif r.op == "regex":
            compiled = re.compile(pat)
            achieved = any(compiled.search(line) is not None for line in lines)
        items.append(
            ImportedAchievement(
                key=r.key,
                title=r.title,
                description=r.description,
                achieved=achieved,
                payload={"watcher_id": spec.id, "format": "text_log"},
                platform="local",
                grade=r.grade,
                is_hidden=r.is_hidden,
            )
        )
    return items


# -- Live Watcher Coordinator -------------------------------------------------


def _file_fingerprint(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


class LiveWatcherManager:
    """Stat-fingerprinted live watcher for Steam `.bin`, shadPS4, and declarative files.

    Designed to run inside :func:`cli.run_monitor` on every poll cycle with
    minimal overhead: untouched files only incur a single ``stat()`` call.
    """

    def __init__(
        self,
        *,
        config: WatcherConfig | None = None,
        config_dir: Path | None = None,
        steam_root: Path | None = None,
        steam_id: str | None = None,
        stats_dir: Path | None = None,
        include_default_shadps4: bool = True,
        cache_root: Path | None = None,
        steam_reader: Callable[..., list[ImportedAchievement]] = read_local_steam_achievements,
    ) -> None:
        self._config_dir = config_dir
        self._config_fp: tuple[int, int] | None = (
            _file_fingerprint(watchers_config_path(config_dir)) if config_dir is not None else None
        )
        if config is not None:
            self._config = config
        elif config_dir is not None:
            try:
                self._config = load_watcher_config(config_dir)
            except WatcherConfigError:
                self._config = WatcherConfig()
        else:
            self._config = WatcherConfig()
        self._steam_root = steam_root
        self._steam_id = steam_id
        self._stats_dir = stats_dir
        self._include_default_shadps4 = include_default_shadps4
        self._cache_root = cache_root
        self._steam_reader = steam_reader
        self._fingerprints: dict[str, tuple[int, int]] = {}
        self._steam_acct_cache: str | None = None
        self._steam_stats_resolved: bool = False

    def _reload_config_if_changed(self) -> None:
        if self._config_dir is None:
            return
        fp = _file_fingerprint(watchers_config_path(self._config_dir))
        if fp == self._config_fp:
            return
        self._config_fp = fp
        try:
            self._config = load_watcher_config(self._config_dir)
        except WatcherConfigError:
            pass

    def _resolve_steam_paths(self) -> tuple[Path | None, str | None]:
        if not self._steam_stats_resolved:
            if self._stats_dir is None:
                self._stats_dir = _find_stats_dir(self._steam_root)
            if self._stats_dir is not None:
                try:
                    self._steam_acct_cache = _detect_account_id(
                        self._stats_dir, self._steam_root, self._steam_id
                    )
                except LocalSteamError:
                    self._steam_acct_cache = None
            self._steam_stats_resolved = True
        return self._stats_dir, self._steam_acct_cache

    def _has_changed(self, key: str, path: Path, *, force: bool = False) -> bool:
        fp = _file_fingerprint(path)
        if fp is None:
            return False
        if not force and self._fingerprints.get(key) == fp:
            return False
        self._fingerprints[key] = fp
        return True

    def poll(
        self,
        conn: sqlite3.Connection,
        *,
        active_game_ids: Sequence[int] = (),
        force_game_ids: Sequence[int] = (),
        clock: Clock = utc_now,
    ) -> list[LiveWatchHit]:
        """Check all configured live watchers and record any newly observed unlocks."""
        self._reload_config_if_changed()
        forced = set(int(x) for x in force_game_ids)
        combined_steam = list(dict.fromkeys([*active_game_ids, *force_game_ids]))
        hits: list[LiveWatchHit] = []
        hits.extend(self._poll_active_steam(conn, combined_steam, forced_game_ids=forced, clock=clock))
        hits.extend(self._poll_shadps4(conn, clock=clock))
        hits.extend(self._poll_rpcs3(conn, clock=clock))
        hits.extend(self._poll_appid_dirs(conn, forced_game_ids=forced, clock=clock))
        hits.extend(self._poll_install_dirs(conn, forced_game_ids=forced, clock=clock))
        hits.extend(self._poll_file_watchers(conn, forced_game_ids=forced, clock=clock))
        hits.extend(self._poll_elden_ring(conn, forced_game_ids=forced, clock=clock))
        hits.extend(self._poll_known_game_saves(conn, forced_game_ids=forced, clock=clock))
        return hits

    def _poll_known_game_saves(
        self,
        conn: sqlite3.Connection,
        *,
        forced_game_ids: set[int] | None = None,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if "PYTEST_CURRENT_TEST" in os.environ:
            return []
        from .game_saves import (
            _find_game_id,
            discover_balatro_saves,
            discover_brotato_saves,
            discover_celeste_saves,
            discover_cuphead_saves,
            discover_generic_save_files_for_game,
            discover_minecraft_saves,
            discover_ror2_saves,
            discover_slay_the_spire_saves,
            discover_stardew_saves,
            discover_subnautica_saves,
            discover_undertale_saves,
            discover_vampire_survivors_saves,
            sync_generic_unencrypted_game_saves,
            sync_known_game_saves,
        )

        specs = (
            ("stardew_valley", "413150", "Stardew Valley", lambda: discover_stardew_saves()),
            ("vampire_survivors", "1794680", "Vampire Survivors", lambda: discover_vampire_survivors_saves()),
            ("cuphead", "268910", "Cuphead", lambda: discover_cuphead_saves()),
            ("celeste", "504230", "Celeste", lambda: discover_celeste_saves(conn)),
            ("minecraft", "", "Minecraft", lambda: discover_minecraft_saves()),
            ("balatro", "2379780", "Balatro", lambda: discover_balatro_saves()),
            ("undertale", "391540", "Undertale", lambda: discover_undertale_saves()),
            ("subnautica", "264710", "Subnautica", lambda: discover_subnautica_saves(conn)),
            ("ror2", "632360", "Risk of Rain 2", lambda: discover_ror2_saves(conn)),
            ("slay_the_spire", "646570", "Slay the Spire", lambda: discover_slay_the_spire_saves(conn)),
            ("brotato", "1942280", "Brotato", lambda: discover_brotato_saves()),
        )
        hits: list[LiveWatchHit] = []
        handled_gids: set[int] = set()
        for gkey, appid, title, disc_fn in specs:
            gid = _find_game_id(conn, appid, title)
            if gid is None:
                continue
            handled_gids.add(gid)
            files = disc_fn()
            if not files:
                continue
            forced = bool(forced_game_ids and gid in forced_game_ids)
            changed = False
            for sf in files:
                try:
                    k = f"gamesave:{gkey}:{str(sf.resolve()).casefold()}"
                except OSError:
                    k = f"gamesave:{gkey}:{str(sf).casefold()}"
                if self._has_changed(k, sf, force=forced):
                    changed = True
            if not changed:
                continue
            try:
                for res in sync_known_game_saves(conn, game_id=gid, clock=clock):
                    if res.newly_unlocked > 0:
                        row = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
                        hits.append(
                            LiveWatchHit(
                                source=f"{gkey}_save",
                                game_id=gid,
                                game_name=str(row["name"]) if row else title,
                                newly_unlocked=res.newly_unlocked,
                            )
                        )
            except (OSError, sqlite3.Error):
                continue

        # Live-watch unencrypted save files for any currently playing game (and any just-exited game)
        live_gids: set[int] = set(forced_game_ids or ())
        try:
            for r_open in conn.execute("SELECT DISTINCT game_id FROM sessions WHERE ended_at IS NULL"):
                live_gids.add(int(r_open[0]))
        except sqlite3.Error:
            pass
        for gid in sorted(live_gids - handled_gids):
            try:
                gfiles = discover_generic_save_files_for_game(conn, gid)
            except OSError:
                continue
            if not gfiles:
                continue
            forced = bool(forced_game_ids and gid in forced_game_ids)
            changed = False
            for sf in gfiles:
                try:
                    k = f"genericsave:{gid}:{str(sf.resolve()).casefold()}"
                except OSError:
                    k = f"genericsave:{gid}:{str(sf).casefold()}"
                if self._has_changed(k, sf, force=forced):
                    changed = True
            if not changed:
                continue
            try:
                for res in sync_generic_unencrypted_game_saves(conn, game_id=gid, clock=clock):
                    if res.newly_unlocked > 0:
                        row = conn.execute("SELECT name FROM games WHERE id = ?", (gid,)).fetchone()
                        hits.append(
                            LiveWatchHit(
                                source="generic_save",
                                game_id=gid,
                                game_name=str(row["name"]) if row else f"Game #{gid}",
                                newly_unlocked=res.newly_unlocked,
                            )
                        )
            except (OSError, sqlite3.Error):
                continue
        return hits

    def _poll_elden_ring(
        self,
        conn: sqlite3.Connection,
        *,
        forced_game_ids: set[int] | None = None,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if "PYTEST_CURRENT_TEST" in os.environ:
            return []
        from .elden_ring_save import (
            discover_elden_ring_save_files,
            find_elden_ring_game_id,
            sync_elden_ring_saves,
        )

        er_gid = find_elden_ring_game_id(conn)
        if er_gid is None:
            return []
        save_files = discover_elden_ring_save_files()
        if not save_files:
            return []
        forced = bool(forced_game_ids and er_gid in forced_game_ids)
        changed = False
        for sf in save_files:
            try:
                key = f"elden_ring:{str(sf.resolve()).casefold()}"
            except OSError:
                key = f"elden_ring:{str(sf).casefold()}"
            if self._has_changed(key, sf, force=forced):
                changed = True
        if not changed:
            return []
        try:
            res = sync_elden_ring_saves(conn, save_files=save_files, game_id=er_gid, clock=clock)
        except (OSError, sqlite3.Error):
            return []
        if res is not None and res.newly_unlocked > 0:
            row = conn.execute("SELECT name FROM games WHERE id = ?", (er_gid,)).fetchone()
            gname = str(row["name"]) if row else "ELDEN RING"
            return [
                LiveWatchHit(
                    source="elden_ring_save",
                    game_id=er_gid,
                    game_name=gname,
                    newly_unlocked=res.newly_unlocked,
                )
            ]
        return []

    def _poll_active_steam(
        self,
        conn: sqlite3.Connection,
        active_game_ids: Sequence[int],
        *,
        forced_game_ids: set[int] | None = None,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if not active_game_ids:
            return []
        sdir, acct = self._resolve_steam_paths()
        if sdir is None or not acct:
            return []
        names = {g.id: g.name for g in list_games(conn)}
        forced = forced_game_ids or set()
        hits: list[LiveWatchHit] = []
        for gid in dict.fromkeys(active_game_ids):
            links = [e for e in list_external_ids(conn, game_id=gid) if e.platform == "steam"]
            if not links:
                continue
            appid = links[0].external_id
            user_bin = sdir / f"UserGameStats_{acct}_{appid}.bin"
            if not self._has_changed(f"steam:{gid}:{appid}", user_bin, force=(gid in forced)):
                continue
            try:
                items = self._steam_reader(
                    appid,
                    steam_root=self._steam_root,
                    steam_id=self._steam_id,
                    stats_dir=sdir,
                )
            except (LocalSteamError, OSError):
                continue
            if not items:
                continue
            summary = record_imported_achievements(
                conn,
                game_id=gid,
                items=items,
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="steam",
                clock=clock,
            )
            if summary.newly_unlocked > 0:
                hits.append(
                    LiveWatchHit(
                        source="steam_local",
                        game_id=gid,
                        game_name=names.get(gid, str(gid)),
                        newly_unlocked=summary.newly_unlocked,
                    )
                )
        return hits

    def _poll_shadps4(
        self,
        conn: sqlite3.Connection,
        *,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        roots: list[Path] = list(self._config.shadps4_dirs)
        if self._include_default_shadps4:
            roots.extend(default_shadps4_roots())
        if not roots:
            return []
        hits: list[LiveWatchHit] = []
        for xml_path in discover_shadps4_trophy_xmls(roots):
            key = f"shadps4:{str(xml_path.resolve()).casefold()}"
            if not self._has_changed(key, xml_path):
                continue
            try:
                res = sync_shadps4_trophy_xml(
                    conn,
                    xml_path,
                    cache_root=self._cache_root,
                    clock=clock,
                )
            except (ShadPS4Error, OSError):
                continue
            if res.summary.newly_unlocked > 0:
                hits.append(
                    LiveWatchHit(
                        source="shadps4",
                        game_id=res.game_id,
                        game_name=res.game_name,
                        newly_unlocked=res.summary.newly_unlocked,
                    )
                )
        return hits

    def _poll_rpcs3(
        self,
        conn: sqlite3.Connection,
        *,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if not self._config.rpcs3_dirs:
            return []
        hits: list[LiveWatchHit] = []
        for tdir in discover_rpcs3_trophy_dirs(self._config.rpcs3_dirs):
            usr = tdir / "TROPUSR.DAT"
            conf = tdir / "TROPCONF.SFM"
            target = usr if usr.is_file() else conf
            key = f"rpcs3:{str(tdir.resolve()).casefold()}"
            if not self._has_changed(key, target):
                continue
            try:
                res = sync_rpcs3_trophy_dir(
                    conn,
                    tdir,
                    cache_root=self._cache_root,
                    clock=clock,
                )
            except (RPCS3Error, OSError):
                continue
            if res.summary.newly_unlocked > 0:
                hits.append(
                    LiveWatchHit(
                        source="rpcs3",
                        game_id=res.game_id,
                        game_name=res.game_name,
                        newly_unlocked=res.summary.newly_unlocked,
                    )
                )
        return hits

    def _poll_appid_dirs(
        self,
        conn: sqlite3.Connection,
        *,
        forced_game_ids: set[int] | None = None,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if not self._config.appid_dirs:
            return []
        appid_to_game: dict[str, tuple[int, str]] = {}
        for row in conn.execute(
            """
            SELECT e.external_id, g.id, g.name
            FROM game_external_ids e
            JOIN games g ON g.id = e.game_id
            WHERE lower(e.platform) = 'steam'
            """
        ):
            appid_to_game[str(row["external_id"]).strip()] = (int(row["id"]), str(row["name"]))
        if not appid_to_game:
            return []
        forced = forced_game_ids or set()
        hits: list[LiveWatchHit] = []
        for appid, fpath, fmt in discover_appid_achievement_files(self._config.appid_dirs):
            match = appid_to_game.get(appid)
            if not match:
                continue
            target_gid, gname = match
            key = f"appid:{appid}:{str(fpath.resolve()).casefold()}"
            if not self._has_changed(key, fpath, force=(target_gid in forced)):
                continue
            spec = FileWatchSpec(id=f"appid_{appid}", game=gname, file_path=fpath, format=fmt)
            synced = sync_file_watch_spec(conn, spec, clock=clock)
            if synced is not None:
                gid, name, summary = synced
                if summary.newly_unlocked > 0:
                    hits.append(
                        LiveWatchHit(
                            source="file_watcher",
                            game_id=gid,
                            game_name=name,
                            newly_unlocked=summary.newly_unlocked,
                        )
                    )
        return hits

    def _poll_install_dirs(
        self,
        conn: sqlite3.Connection,
        *,
        forced_game_ids: set[int] | None = None,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if not self._config.scan_install_dirs:
            return []
        forced = forced_game_ids or set()
        hits: list[LiveWatchHit] = []
        for target_gid, gname, fpath, fmt in discover_install_dir_achievement_files(conn):
            key = f"install:{target_gid}:{str(fpath.resolve()).casefold()}"
            if not self._has_changed(key, fpath, force=(target_gid in forced)):
                continue
            spec = FileWatchSpec(id=f"install_{target_gid}", game=gname, file_path=fpath, format=fmt)
            synced = sync_file_watch_spec(conn, spec, clock=clock)
            if synced is not None:
                gid, name, summary = synced
                if summary.newly_unlocked > 0:
                    hits.append(
                        LiveWatchHit(
                            source="file_watcher",
                            game_id=gid,
                            game_name=name,
                            newly_unlocked=summary.newly_unlocked,
                        )
                    )
        return hits

    def _poll_file_watchers(
        self,
        conn: sqlite3.Connection,
        *,
        forced_game_ids: set[int] | None = None,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if not self._config.file_watchers:
            return []
        forced = forced_game_ids or set()
        forced_names: set[str] = set()
        if forced:
            for g in list_games(conn):
                if g.id in forced:
                    forced_names.add(g.name.casefold())
        hits: list[LiveWatchHit] = []
        for spec in self._config.file_watchers:
            key = f"fw:{spec.id}:{str(spec.file_path).casefold()}"
            force_this = bool(forced_names and spec.game.strip().casefold() in forced_names)
            if not self._has_changed(key, spec.file_path, force=force_this):
                continue
            synced = sync_file_watch_spec(conn, spec, clock=clock)
            if synced is None:
                continue
            gid, gname, summary = synced
            if summary.newly_unlocked > 0:
                hits.append(
                    LiveWatchHit(
                        source="file_watcher",
                        game_id=gid,
                        game_name=gname,
                        newly_unlocked=summary.newly_unlocked,
                    )
                )
        return hits
