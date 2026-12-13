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


@dataclass(frozen=True)
class ExternalId:
    game_id: int
    platform: str
    external_id: str
    extra: dict[str, Any]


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
    return Matcher(list_rules(conn))
