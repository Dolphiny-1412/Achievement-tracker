"""Game registry and process matching (operation (a): game detection).

The matcher answers one question: "which registered games does this process
belong to?" It deliberately returns *all* candidates rather than picking one,
so the session tracker can refuse to guess when a process is ambiguous.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable

from .db import transaction
from .processes import ProcessInfo
from .timeutil import Clock, to_iso, utc_now

VALID_EXTERNAL_PLATFORMS = frozenset({"steam", "psn", "retroachievements", "xbox", "gog", "epic"})

PORTABLE_DRIVE_TOKEN = "{DRIVE}"
_WIN_DRIVE_PATH = re.compile(r"^([a-z]):(/.*)$")
_DRIVE_INPUT_PREFIX = re.compile(r"^(\{drive\}|[a-z]):([\\/].*)$", re.IGNORECASE)


@dataclass(frozen=True)
class Game:
    id: int
    name: str


@dataclass(frozen=True)
class ExecutableRule:
    game_id: int
    process_name: str | None
    exe_path: str | None
    excluded: bool
    install_dir: str | None = None


class RegistryError(ValueError):
    """Invalid registry input (duplicate name, empty rule, unknown game...)."""


def normalize_name(name: str) -> str:
    """Process names compare case-insensitively, as they do on Windows."""
    return name.strip().casefold()


_SLASHES = re.compile(r"/+")
_TRADEMARK_RE = re.compile(r"[™®©]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def canonical_title_key(name: str) -> str:
    """Punctuation/trademark-insensitive title key for duplicate & cross-platform matching."""
    cleaned = _TRADEMARK_RE.sub("", name.strip().replace("'", "").replace("’", ""))
    return _NON_ALNUM_RE.sub(" ", cleaned.casefold()).strip()


def normalize_path(path: str) -> str:
    """Compare paths ignoring case and slash direction.

    Windows paths are case-insensitive and accept both separators; this is
    a comparison key only, never used to open files.
    """
    unified = _SLASHES.sub("/", path.strip().replace("\\", "/"))
    return unified.rstrip("/").casefold()


def add_game(conn: sqlite3.Connection, name: str, *, clock: Clock = utc_now) -> int:
    clean = name.strip()
    if not clean:
        raise RegistryError("game name must not be empty")
    try:
        cur = conn.execute(
            "INSERT INTO games (name, created_at) VALUES (?, ?)", (clean, to_iso(clock()))
        )
    except sqlite3.IntegrityError as exc:
        raise RegistryError(f"a game named {clean!r} already exists") from exc
    return int(cur.lastrowid)


def rename_game(conn: sqlite3.Connection, game_id: int, new_name: str) -> None:
    """Rename a registered game without disturbing its rules, sessions, or unlocks."""
    clean = new_name.strip()
    if not clean:
        raise RegistryError("game name must not be empty")
    try:
        cur = conn.execute("UPDATE games SET name = ? WHERE id = ?", (clean, game_id))
    except sqlite3.IntegrityError as exc:
        raise RegistryError(f"a game named {clean!r} already exists") from exc
    if cur.rowcount == 0:
        raise RegistryError(f"no game with id {game_id}")


VALID_GAME_CATEGORIES = frozenset({"game", "app"})
DEVICE_ORDER: tuple[str, ...] = (
    "pc",
    "ps5",
    "ps4",
    "ps3",
    "psvita",
    "xbox",
    "switch",
    "steam_deck",
    "mobile",
    "retro",
)
VALID_DEVICES = frozenset(DEVICE_ORDER)
_DEVICE_RANK = {d: i for i, d in enumerate(DEVICE_ORDER)}


def sort_devices(devices: Iterable[str]) -> list[str]:
    clean = {str(d).strip().lower() for d in devices if d and str(d).strip().lower() in VALID_DEVICES}
    return sorted(clean, key=lambda d: _DEVICE_RANK.get(d, 99))


def set_game_devices(
    conn: sqlite3.Connection, game_id: int, devices: Iterable[str] | None
) -> list[str] | None:
    """Save an explicit list of console/device tags for ``game_id`` (or None for auto-detect)."""
    if devices is None:
        raw_val = None
        cleaned: list[str] | None = None
    else:
        bad = [str(d) for d in devices if str(d).strip().lower() not in VALID_DEVICES]
        if bad:
            raise RegistryError(f"unsupported device(s): {bad}; valid: {list(DEVICE_ORDER)}")
        cleaned = sort_devices(devices)
        raw_val = json.dumps(cleaned) if cleaned else None
        if raw_val is None:
            cleaned = None
    cur = conn.execute("UPDATE games SET devices = ? WHERE id = ?", (raw_val, game_id))
    if cur.rowcount == 0:
        raise RegistryError(f"no game with id {game_id}")
    return cleaned


def set_game_category(conn: sqlite3.Connection, game_id: int, category: str) -> None:
    """Classify a registered entry as a ``'game'`` or non-game ``'app'``."""
    clean = category.strip().lower()
    if clean not in VALID_GAME_CATEGORIES:
        raise RegistryError(f"category must be one of {sorted(VALID_GAME_CATEGORIES)}")
    cur = conn.execute("UPDATE games SET category = ? WHERE id = ?", (clean, game_id))
    if cur.rowcount == 0:
        raise RegistryError(f"no game with id {game_id}")


def set_game_hidden(conn: sqlite3.Connection, game_id: int, hidden: bool) -> bool:
    """Hide or unhide a registered game/app from the profile, library, and global achievements."""
    flag = 1 if hidden else 0
    cur = conn.execute("UPDATE games SET hidden = ? WHERE id = ?", (flag, game_id))
    if cur.rowcount == 0:
        raise RegistryError(f"no game with id {game_id}")
    return bool(flag)


def add_executable(
    conn: sqlite3.Connection,
    game_id: int,
    *,
    process_name: str | None = None,
    exe_path: str | None = None,
    install_dir: str | None = None,
    excluded: bool = False,
    clock: Clock = utc_now,
) -> int:
    process_name = process_name.strip() if process_name and process_name.strip() else None
    exe_path = exe_path.strip() if exe_path and exe_path.strip() else None
    install_dir = install_dir.strip() if install_dir and install_dir.strip() else None
    if process_name is None and exe_path is None and install_dir is None:
        raise RegistryError("a rule needs a process name, an exe path, an install dir, or a combination")
    if process_name is not None and ("/" in process_name or "\\" in process_name):
        raise RegistryError("process name must be a bare file name; use exe_path for paths")
    try:
        cur = conn.execute(
            """
            INSERT INTO game_executables
                (game_id, process_name, exe_path, install_dir, excluded, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (game_id, process_name, exe_path, install_dir, int(excluded), to_iso(clock())),
        )
    except sqlite3.IntegrityError as exc:
        raise RegistryError(f"no game with id {game_id}") from exc
    return int(cur.lastrowid)


def add_alias(conn: sqlite3.Connection, game_id: int, alias: str) -> int:
    clean = alias.strip()
    if not clean:
        raise RegistryError("alias must not be empty")
    try:
        cur = conn.execute(
            "INSERT INTO game_aliases (game_id, alias) VALUES (?, ?)", (game_id, clean)
        )
    except sqlite3.IntegrityError as exc:
        raise RegistryError(f"alias {clean!r} is taken or game {game_id} does not exist") from exc
    return int(cur.lastrowid)


def list_games(conn: sqlite3.Connection) -> list[Game]:
    rows = conn.execute("SELECT id, name FROM games ORDER BY name COLLATE NOCASE").fetchall()
    return [Game(int(r["id"]), r["name"]) for r in rows]


def find_game(conn: sqlite3.Connection, name_or_alias: str) -> Game | None:
    """Look a game up by exact name or alias, case-insensitively."""
    key = name_or_alias.strip()
    row = conn.execute(
        """
        SELECT g.id, g.name FROM games g WHERE g.name = ? COLLATE NOCASE
        UNION
        SELECT g.id, g.name FROM games g JOIN game_aliases a ON a.game_id = g.id
        WHERE a.alias = ? COLLATE NOCASE
        LIMIT 1
        """,
        (key, key),
    ).fetchone()
    return Game(int(row["id"]), row["name"]) if row else None


def find_game_loose(conn: sqlite3.Connection, title: str) -> Game | None:
    """Match by exact name/alias first, then by punctuation/trademark-stripped canonical title."""
    exact = find_game(conn, title)
    if exact is not None:
        return exact
    want = canonical_title_key(title)
    if not want:
        return None
    for g in list_games(conn):
        if canonical_title_key(g.name) == want:
            return g
    return None


@dataclass(frozen=True)
class MergeSummary:
    source_id: int
    source_name: str
    target_id: int
    target_name: str
    sessions_moved: int
    achievements_moved: int
    achievements_deduped: int
    rules_moved: int
    external_ids_moved: int


def find_duplicate_candidates(conn: sqlite3.Connection) -> list[list[Game]]:
    """Return groups of 2+ registered games that share the same canonical title key."""
    buckets: dict[str, list[Game]] = {}
    for g in list_games(conn):
        key = canonical_title_key(g.name)
        if key:
            buckets.setdefault(key, []).append(g)
    return [group for group in buckets.values() if len(group) > 1]


def merge_games(conn: sqlite3.Connection, source_id: int, target_id: int) -> MergeSummary:
    """Merge ``source_id`` into ``target_id`` atomically without losing any history.

    Moves executable rules, aliases (adding ``source.name`` as an alias of
    ``target``), external platform IDs, sessions, events, and achievements
    (deduplicating identical ``(source, key)`` achievements while keeping the
    earliest unlock). Refuses if both games have an active open session.
    """
    if source_id == target_id:
        raise RegistryError("cannot merge a game into itself")
    src = conn.execute("SELECT id, name FROM games WHERE id = ?", (source_id,)).fetchone()
    dst = conn.execute("SELECT id, name FROM games WHERE id = ?", (target_id,)).fetchone()
    if src is None:
        raise RegistryError(f"no source game with id {source_id}")
    if dst is None:
        raise RegistryError(f"no target game with id {target_id}")

    src_name = str(src["name"])
    dst_name = str(dst["name"])

    with transaction(conn):
        src_open = conn.execute(
            "SELECT 1 FROM sessions WHERE game_id = ? AND ended_at IS NULL", (source_id,)
        ).fetchone()
        dst_open = conn.execute(
            "SELECT 1 FROM sessions WHERE game_id = ? AND ended_at IS NULL", (target_id,)
        ).fetchone()
        if src_open is not None and dst_open is not None:
            raise RegistryError(
                f"both {src_name!r} and {dst_name!r} have an active session; close one before merging"
            )

        # 1. Executable rules (skip exact duplicates already on target)
        existing_rules = {
            (r["process_name"], r["exe_path"], r["install_dir"], int(r["excluded"]))
            for r in conn.execute(
                "SELECT process_name, exe_path, install_dir, excluded FROM game_executables WHERE game_id = ?",
                (target_id,),
            )
        }
        rules_moved = 0
        for r in conn.execute(
            "SELECT id, process_name, exe_path, install_dir, excluded FROM game_executables WHERE game_id = ?",
            (source_id,),
        ).fetchall():
            sig = (r["process_name"], r["exe_path"], r["install_dir"], int(r["excluded"]))
            if sig in existing_rules:
                conn.execute("DELETE FROM game_executables WHERE id = ?", (r["id"],))
            else:
                conn.execute(
                    "UPDATE game_executables SET game_id = ? WHERE id = ?", (target_id, r["id"])
                )
                existing_rules.add(sig)
                rules_moved += 1

        # 2. Aliases (move existing aliases, and preserve source.name as an alias if unused)
        conn.execute("UPDATE game_aliases SET game_id = ? WHERE game_id = ?", (target_id, source_id))

        # 3. External IDs
        ext_cur = conn.execute(
            "UPDATE game_external_ids SET game_id = ? WHERE game_id = ?", (target_id, source_id)
        )
        external_ids_moved = ext_cur.rowcount

        # 4. Sessions & events
        sess_cur = conn.execute(
            "UPDATE sessions SET game_id = ? WHERE game_id = ?", (target_id, source_id)
        )
        sessions_moved = sess_cur.rowcount
        conn.execute(
            "UPDATE achievement_events SET game_id = ? WHERE game_id = ?", (target_id, source_id)
        )

        # 5. Achievements & unlocks (handle (source, key) collisions cleanly)
        ach_moved = 0
        ach_deduped = 0
        src_achs = conn.execute(
            """
            SELECT id, source, key, description, platform, grade,
                   icon_url, icon_path, icon_locked_url, icon_locked_path
            FROM achievements WHERE game_id = ?
            """,
            (source_id,),
        ).fetchall()
        for a in src_achs:
            dst_a = conn.execute(
                "SELECT id FROM achievements WHERE game_id = ? AND source = ? AND key = ?",
                (target_id, a["source"], a["key"]),
            ).fetchone()
            if dst_a is None:
                conn.execute(
                    "UPDATE achievements SET game_id = ? WHERE id = ?", (target_id, a["id"])
                )
                ach_moved += 1
                continue

            dst_aid = int(dst_a["id"])
            src_aid = int(a["id"])
            conn.execute(
                """
                UPDATE achievements
                SET description      = coalesce(description, ?),
                    platform         = coalesce(platform, ?),
                    grade            = coalesce(grade, ?),
                    icon_url         = coalesce(icon_url, ?),
                    icon_path        = coalesce(icon_path, ?),
                    icon_locked_url  = coalesce(icon_locked_url, ?),
                    icon_locked_path = coalesce(icon_locked_path, ?)
                WHERE id = ?
                """,
                (
                    a["description"],
                    a["platform"],
                    a["grade"],
                    a["icon_url"],
                    a["icon_path"],
                    a["icon_locked_url"],
                    a["icon_locked_path"],
                    dst_aid,
                ),
            )
            src_u = conn.execute(
                "SELECT unlocked_at, verification_level, origin, event_id, recorded_at "
                "FROM achievement_unlocks WHERE achievement_id = ?",
                (src_aid,),
            ).fetchone()
            dst_u = conn.execute(
                "SELECT unlocked_at FROM achievement_unlocks WHERE achievement_id = ?",
                (dst_aid,),
            ).fetchone()
            if src_u is not None:
                if dst_u is None:
                    conn.execute(
                        "UPDATE achievement_unlocks SET achievement_id = ? WHERE achievement_id = ?",
                        (dst_aid, src_aid),
                    )
                else:
                    if str(src_u["unlocked_at"]) < str(dst_u["unlocked_at"]):
                        conn.execute(
                            "UPDATE achievement_unlocks SET unlocked_at = ? WHERE achievement_id = ?",
                            (src_u["unlocked_at"], dst_aid),
                        )
                    conn.execute("DELETE FROM achievement_unlocks WHERE achievement_id = ?", (src_aid,))
            conn.execute("DELETE FROM achievements WHERE id = ?", (src_aid,))
            ach_deduped += 1

        # 6. Delete source game row, then add its old name as an alias of target if distinct
        conn.execute("DELETE FROM games WHERE id = ?", (source_id,))
        if src_name.casefold() != dst_name.casefold():
            conn.execute(
                "INSERT OR IGNORE INTO game_aliases (game_id, alias) VALUES (?, ?)",
                (target_id, src_name),
            )

    return MergeSummary(
        source_id=source_id,
        source_name=src_name,
        target_id=target_id,
        target_name=dst_name,
        sessions_moved=sessions_moved,
        achievements_moved=ach_moved,
        achievements_deduped=ach_deduped,
        rules_moved=rules_moved,
        external_ids_moved=external_ids_moved,
    )


@dataclass(frozen=True)
class ExternalId:
    game_id: int
    platform: str
    external_id: str
    extra: dict[str, Any]


@dataclass(frozen=True)
class UnlinkSummary:
    game_id: int
    name: str
    external_ids_removed: int
    achievements_removed: int
    disable_auto_match: bool


def set_game_auto_match(conn: sqlite3.Connection, game_id: int, *, disabled: bool) -> str:
    """Enable or disable automatic Steam/PSN title matching for ``game_id``."""
    with transaction(conn):
        row = conn.execute("SELECT name FROM games WHERE id = ?", (game_id,)).fetchone()
        if row is None:
            raise RegistryError(f"no game with id {game_id}")
        conn.execute(
            "UPDATE games SET disable_auto_match = ? WHERE id = ?",
            (1 if disabled else 0, game_id),
        )
        return str(row["name"])


def unlink_game_platform_match(
    conn: sqlite3.Connection,
    game_id: int,
    *,
    platform: str | None = None,
    disable_auto_match: bool = True,
) -> UnlinkSummary:
    """Remove a wrong store match (Steam/PSN/etc.) from ``game_id`` without losing PC sessions or saves.

    Deletes the mismatched ``game_external_ids``, ``platform_import`` achievements
    (cascading unlocks/hints), store ``game_platform_playtime``, and stale store
    cover/banner art, then sets ``disable_auto_match = 1`` so future scans never
    re-attach the same unrelated store title.
    """
    plat = platform.strip().lower() if platform else None
    if plat is not None and plat not in VALID_EXTERNAL_PLATFORMS:
        raise RegistryError(f"unsupported platform {platform!r}")

    with transaction(conn):
        row = conn.execute("SELECT name FROM games WHERE id = ?", (game_id,)).fetchone()
        if row is None:
            raise RegistryError(f"no game with id {game_id}")
        gname = str(row["name"])

        if plat is not None:
            ext_cur = conn.execute(
                "DELETE FROM game_external_ids WHERE game_id = ? AND lower(platform) = ?",
                (game_id, plat),
            )
            ach_cur = conn.execute(
                "DELETE FROM achievements WHERE game_id = ? AND source = 'platform_import' AND lower(coalesce(platform, '')) = ?",
                (game_id, plat),
            )
            conn.execute(
                "DELETE FROM game_platform_playtime WHERE game_id = ? AND lower(platform) = ?",
                (game_id, plat),
            )
        else:
            ext_cur = conn.execute(
                "DELETE FROM game_external_ids WHERE game_id = ?",
                (game_id,),
            )
            ach_cur = conn.execute(
                "DELETE FROM achievements WHERE game_id = ? AND source = 'platform_import'",
                (game_id,),
            )
            conn.execute(
                "DELETE FROM game_platform_playtime WHERE game_id = ?",
                (game_id,),
            )

        conn.execute(
            """
            UPDATE games
            SET icon_url = NULL,
                icon_path = NULL,
                hero_path = NULL,
                sidebar_icon_path = NULL,
                disable_auto_match = CASE WHEN ? = 1 THEN 1 ELSE disable_auto_match END
            WHERE id = ?
            """,
            (1 if disable_auto_match else 0, game_id),
        )

    return UnlinkSummary(
        game_id=game_id,
        name=gname,
        external_ids_removed=ext_cur.rowcount,
        achievements_removed=ach_cur.rowcount,
        disable_auto_match=disable_auto_match,
    )


def set_external_id(
    conn: sqlite3.Connection,
    game_id: int,
    platform: str,
    external_id: str,
    *,
    extra: dict[str, Any] | None = None,
    clock: Clock = utc_now,
) -> None:
    """Link a registered game to an external platform identifier (idempotent)."""
    plat = platform.strip().lower()
    if plat not in VALID_EXTERNAL_PLATFORMS:
        raise RegistryError(f"unsupported platform {platform!r}")
    ext = str(external_id).strip()
    if not ext:
        raise RegistryError("external_id must not be empty")
    body = json.dumps(dict(extra or {}), sort_keys=True, separators=(",", ":"))
    try:
        conn.execute(
            """
            INSERT INTO game_external_ids (game_id, platform, external_id, extra, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (platform, external_id) DO UPDATE SET
                game_id = excluded.game_id,
                extra = excluded.extra
            """,
            (game_id, plat, ext, body, to_iso(clock())),
        )
    except sqlite3.IntegrityError as exc:
        raise RegistryError(f"no game with id {game_id}") from exc


def find_game_by_external_id(
    conn: sqlite3.Connection, platform: str, external_id: str
) -> Game | None:
    row = conn.execute(
        """
        SELECT g.id, g.name
        FROM games g
        JOIN game_external_ids e ON e.game_id = g.id
        WHERE e.platform = ? AND e.external_id = ?
        """,
        (platform.strip().lower(), str(external_id).strip()),
    ).fetchone()
    return Game(int(row["id"]), row["name"]) if row else None


def list_external_ids(conn: sqlite3.Connection, game_id: int | None = None) -> list[ExternalId]:
    sql = "SELECT game_id, platform, external_id, extra FROM game_external_ids"
    params: tuple = ()
    if game_id is not None:
        sql += " WHERE game_id = ?"
        params = (game_id,)
    sql += " ORDER BY platform, external_id"
    return [
        ExternalId(
            int(r["game_id"]),
            r["platform"],
            r["external_id"],
            json.loads(r["extra"]),
        )
        for r in conn.execute(sql, params)
    ]


def list_rules(conn: sqlite3.Connection, game_id: int | None = None) -> list[ExecutableRule]:
    sql = "SELECT game_id, process_name, exe_path, install_dir, excluded FROM game_executables"
    params: tuple = ()
    if game_id is not None:
        sql += " WHERE game_id = ?"
        params = (game_id,)
    sql += " ORDER BY id"
    return [
        ExecutableRule(
            int(r["game_id"]),
            r["process_name"],
            r["exe_path"],
            bool(r["excluded"]),
            r["install_dir"],
        )
        for r in conn.execute(sql, params)
    ]


def _normalize_drive_spec(spec: str) -> str:
    clean = spec.strip().rstrip(":\\/")
    if clean.casefold() == PORTABLE_DRIVE_TOKEN.casefold():
        return PORTABLE_DRIVE_TOKEN
    if len(clean) == 1 and clean.isascii() and clean.isalpha():
        return clean.upper()
    raise RegistryError(f"drive must be a single letter (e.g. 'E') or {PORTABLE_DRIVE_TOKEN!r}, got {spec!r}")


def _rewrite_drive(path: str | None, old_spec: str, new_spec: str) -> str | None:
    if path is None:
        return None
    match = _DRIVE_INPUT_PREFIX.match(path.strip())
    if not match:
        return path
    if match.group(1).casefold() != old_spec.casefold():
        return path
    return f"{new_spec}:{match.group(2)}"


def relocate_drive(conn: sqlite3.Connection, old_drive: str, new_drive: str) -> int:
    """Rewrite ``exe_path`` and ``install_dir`` rules from one drive to another.

    Use this when Windows mounts a removable drive under a new letter
    (for example ``E`` -> ``F``), or pass ``new_drive='{DRIVE}'`` to make
    paths on that drive match regardless of drive letter.
    Returns the number of rule rows updated.
    """
    old_spec = _normalize_drive_spec(old_drive)
    new_spec = _normalize_drive_spec(new_drive)
    if old_spec.casefold() == new_spec.casefold():
        return 0

    rows = conn.execute(
        "SELECT id, exe_path, install_dir FROM game_executables WHERE exe_path IS NOT NULL OR install_dir IS NOT NULL"
    ).fetchall()
    updated = 0
    with transaction(conn):
        for r in rows:
            new_exe = _rewrite_drive(r["exe_path"], old_spec, new_spec)
            new_dir = _rewrite_drive(r["install_dir"], old_spec, new_spec)
            if new_exe != r["exe_path"] or new_dir != r["install_dir"]:
                conn.execute(
                    "UPDATE game_executables SET exe_path = ?, install_dir = ? WHERE id = ?",
                    (new_exe, new_dir, r["id"]),
                )
                updated += 1
    return updated


def _match_exe_path(rule_path: str, proc_path: str | None) -> bool:
    if proc_path is None:
        return False
    if rule_path.startswith("{drive}:/"):
        m = _WIN_DRIVE_PATH.match(proc_path)
        return m is not None and m.group(2) == rule_path[len("{drive}:") :]
    return rule_path == proc_path


def _match_install_dir(rule_dir: str, proc_path: str | None) -> bool:
    if proc_path is None:
        return False
    if rule_dir == "{drive}:" or rule_dir.startswith("{drive}:/"):
        m = _WIN_DRIVE_PATH.match(proc_path)
        if m is None:
            return False
        dir_rest = rule_dir[len("{drive}:") :]
        return m.group(2).startswith(dir_rest + "/")
    return proc_path.startswith(rule_dir + "/")


class Matcher:
    """Map processes to candidate games using the executable rules.

    A rule matches when every field it specifies matches. A rule with an
    ``exe_path`` or ``install_dir`` never matches a process whose path is
    hidden (None): we do not guess. ``install_dir`` checks a strict directory
    boundary (``path.startswith(dir + "/")``) so ``.../Portal`` never matches
    ``.../Portal 2/portal2.exe``. Rules starting with ``{DRIVE}:\\`` match the
    same relative path on any Windows drive letter (for removable drives).
    Excluded rules win: if any excluded rule for game G matches a process, G is
    removed from that process's candidates.
    """

    def __init__(self, rules: Iterable[ExecutableRule]) -> None:
        self._rules = [
            (
                rule,
                normalize_name(rule.process_name) if rule.process_name else None,
                normalize_path(rule.exe_path) if rule.exe_path else None,
                normalize_path(rule.install_dir) if rule.install_dir else None,
            )
            for rule in rules
        ]

    def match(self, proc: ProcessInfo) -> frozenset[int]:
        name = normalize_name(proc.name)
        path = normalize_path(proc.exe_path) if proc.exe_path else None
        included: set[int] = set()
        excluded: set[int] = set()
        for rule, rule_name, rule_path, rule_dir in self._rules:
            if rule_name is not None and rule_name != name:
                continue
            if rule_path is not None and not _match_exe_path(rule_path, path):
                continue
            if rule_dir is not None and not _match_install_dir(rule_dir, path):
                continue
            (excluded if rule.excluded else included).add(rule.game_id)
        return frozenset(included - excluded)


def load_matcher(conn: sqlite3.Connection) -> Matcher:
    """Build a Matcher for active visible games only (``category = 'app'`` or ``hidden = 1`` are ignored)."""
    rows = conn.execute(
        """
        SELECT ge.game_id, ge.process_name, ge.exe_path, ge.install_dir, ge.excluded
        FROM game_executables ge
        JOIN games g ON g.id = ge.game_id
        WHERE g.category = 'game' AND g.hidden = 0
        ORDER BY ge.id
        """
    ).fetchall()
    return Matcher(
        [
            ExecutableRule(
                game_id=int(r["game_id"]),
                process_name=r["process_name"],
                exe_path=r["exe_path"],
                excluded=bool(r["excluded"]),
                install_dir=r["install_dir"],
            )
            for r in rows
        ]
    )
