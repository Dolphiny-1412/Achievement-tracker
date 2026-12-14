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
import json
import re
import sqlite3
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
from .timeutil import Clock, from_iso, utc_now
from .unlocks import ImportRecordSummary, record_imported_achievements

WATCHER_SCHEMA_VERSION = 1
MAX_WATCH_FILE_BYTES = 2 * 1024 * 1024
MAX_REGEX_LENGTH = 200
VALID_FORMATS = frozenset({"json", "ini", "text_log", "json_map", "ini_map"})
BULK_MAP_FORMATS = frozenset({"json_map", "ini_map"})
VALID_OPS = frozenset({"truthy", "equals", "gte", "contains", "regex"})
VALID_GRADES = frozenset({"bronze", "silver", "gold", "platinum"})
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_EARNED_KEYS = ("earned", "achieved", "unlocked", "completed", "state")
_TIME_KEYS = ("earned_time", "unlock_time", "unlocktime", "unlocked_at", "timestamp", "time")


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

    return WatcherConfig(
        shadps4_dirs=shad_dirs,
        rpcs3_dirs=rpcs3_dirs,
        appid_dirs=appid_dirs,
        file_watchers=tuple(specs),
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


def _eval_json_map(spec: FileWatchSpec, text: str) -> list[ImportedAchievement]:
    """Parse a generic JSON key->state mapping or list of achievement state objects."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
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

        if isinstance(val, Mapping):
            lower_map = {str(k).lower(): v for k, v in val.items()}
            for ek in _EARNED_KEYS:
                if ek in lower_map:
                    achieved = _parse_bool_flag(lower_map[ek])
                    break
            for tk in _TIME_KEYS:
                if tk in lower_map:
                    unlocked_at = _parse_flexible_timestamp(lower_map[tk])
                    if unlocked_at is not None:
                        break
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
            )
        )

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
    """Parse a generic INI file storing achievement unlock flags.

    Supports both per-achievement sections (``[ACH_KEY]`` with ``Achieved`` / ``Earned`` /
    ``Unlocked`` / ``State``) and flat list sections (``[SteamAchievements]`` / ``[Achievements]``
    with numeric entries like ``00000 = ACH_KEY``).
    """
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text.lstrip("\ufeff"))
    except configparser.Error:
        return []
    items: list[ImportedAchievement] = []
    seen_keys: set[str] = set()
    for section in parser.sections():
        sec_map = {k.lower(): v for k, v in parser.items(section)}
        earned_val = None
        for ek in _EARNED_KEYS:
            if ek in sec_map:
                earned_val = sec_map[ek]
                break
        if earned_val is None:
            if section.strip().lower() in ("achievements", "steamachievements", "unlocked"):
                for k, v in sec_map.items():
                    if k.isdigit():
                        ach_key = v.strip()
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
            continue
        achieved = _parse_bool_flag(earned_val)
        unlocked_at: datetime | None = None
        for tk in _TIME_KEYS:
            if tk in sec_map:
                unlocked_at = _parse_flexible_timestamp(sec_map[tk])
                if unlocked_at is not None:
                    break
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
            )
        )
    return items


def _enrich_from_existing_catalog(
    conn: sqlite3.Connection, game_id: int, items: Sequence[ImportedAchievement]
) -> list[ImportedAchievement]:
    """Attach known titles/descriptions/grades/icons/rarity from any existing catalog for this game."""
    if not items:
        return []
    by_key: dict[str, sqlite3.Row] = {}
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

    enriched: list[ImportedAchievement] = []
    for item in items:
        ref = by_key.get(item.key.casefold())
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


_APPID_CANDIDATE_FILES: tuple[tuple[str, str], ...] = (
    ("achievements.json", "json_map"),
    ("achievements.ini", "ini_map"),
    ("stats/achievements.json", "json_map"),
    ("stats/achievements.ini", "ini_map"),
)


def discover_appid_achievement_files(roots: Sequence[Path]) -> list[tuple[str, Path, str]]:
    """Find ``<root>/<numeric_appid>/achievements.(json|ini)`` files inside user-selected folders."""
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
            for rel, fmt in _APPID_CANDIDATE_FILES:
                cand = child / rel
                try:
                    if not cand.is_file():
                        continue
                    key = str(cand.resolve()).casefold()
                except OSError:
                    continue
                if key not in seen:
                    seen.add(key)
                    found.append((appid, cand, fmt))
                break
    return found


def sync_appid_directory(
    conn: sqlite3.Connection,
    root: Path,
    *,
    clock: Clock = utc_now,
) -> list[tuple[int, str, str, ImportRecordSummary]]:
    """Match numeric AppID subfolders under ``root`` to registered Steam-linked games and sync."""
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
    return game.id, game.name, summary


def evaluate_file_watch_spec(spec: FileWatchSpec, content: bytes) -> list[ImportedAchievement]:
    """Pure declarative evaluation of a watched file's raw bytes against ``spec``."""
    if len(content) > MAX_WATCH_FILE_BYTES:
        return []
    text = content.decode("utf-8-sig", errors="replace")
    if spec.format == "json_map":
        return _eval_json_map(spec, text)
    if spec.format == "ini_map":
        return _eval_ini_map(spec, text)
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
        parser = configparser.ConfigParser(interpolation=None)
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

    def _has_changed(self, key: str, path: Path) -> bool:
        fp = _file_fingerprint(path)
        if fp is None:
            return False
        if self._fingerprints.get(key) == fp:
            return False
        self._fingerprints[key] = fp
        return True

    def poll(
        self,
        conn: sqlite3.Connection,
        *,
        active_game_ids: Sequence[int] = (),
        clock: Clock = utc_now,
    ) -> list[LiveWatchHit]:
        """Check all configured live watchers and record any newly observed unlocks."""
        self._reload_config_if_changed()
        hits: list[LiveWatchHit] = []
        hits.extend(self._poll_active_steam(conn, active_game_ids, clock=clock))
        hits.extend(self._poll_shadps4(conn, clock=clock))
        hits.extend(self._poll_rpcs3(conn, clock=clock))
        hits.extend(self._poll_appid_dirs(conn, clock=clock))
        hits.extend(self._poll_file_watchers(conn, clock=clock))
        return hits

    def _poll_active_steam(
        self,
        conn: sqlite3.Connection,
        active_game_ids: Sequence[int],
        *,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if not active_game_ids:
            return []
        sdir, acct = self._resolve_steam_paths()
        if sdir is None or not acct:
            return []
        names = {g.id: g.name for g in list_games(conn)}
        hits: list[LiveWatchHit] = []
        for gid in dict.fromkeys(active_game_ids):
            links = [e for e in list_external_ids(conn, game_id=gid) if e.platform == "steam"]
            if not links:
                continue
            appid = links[0].external_id
            user_bin = sdir / f"UserGameStats_{acct}_{appid}.bin"
            if not self._has_changed(f"steam:{gid}:{appid}", user_bin):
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
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if not self._config.appid_dirs:
            return []
        appid_to_game: dict[str, str] = {}
        for row in conn.execute(
            """
            SELECT e.external_id, g.name
            FROM game_external_ids e
            JOIN games g ON g.id = e.game_id
            WHERE lower(e.platform) = 'steam'
            """
        ):
            appid_to_game[str(row["external_id"]).strip()] = str(row["name"])
        if not appid_to_game:
            return []
        hits: list[LiveWatchHit] = []
        for appid, fpath, fmt in discover_appid_achievement_files(self._config.appid_dirs):
            gname = appid_to_game.get(appid)
            if not gname:
                continue
            key = f"appid:{appid}:{str(fpath.resolve()).casefold()}"
            if not self._has_changed(key, fpath):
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

    def _poll_file_watchers(
        self,
        conn: sqlite3.Connection,
        *,
        clock: Clock,
    ) -> list[LiveWatchHit]:
        if not self._config.file_watchers:
            return []
        hits: list[LiveWatchHit] = []
        for spec in self._config.file_watchers:
            key = f"fw:{spec.id}:{str(spec.file_path).casefold()}"
            if not self._has_changed(key, spec.file_path):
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
