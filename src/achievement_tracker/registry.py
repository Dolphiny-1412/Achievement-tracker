"""Game registry and process matching (operation (a): game detection).

The matcher answers one question: "which registered games does this process
belong to?" It deliberately returns *all* candidates rather than picking one,
so the session tracker can refuse to guess when a process is ambiguous.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Iterable

from .processes import ProcessInfo
from .timeutil import Clock, to_iso, utc_now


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


class Matcher:
    """Map processes to candidate games using the executable rules.

    A rule matches when every field it specifies matches. A rule with an
    ``exe_path`` or ``install_dir`` never matches a process whose path is
    hidden (None): we do not guess. ``install_dir`` checks a strict directory
    boundary (``path.startswith(dir + "/")``) so ``.../Portal`` never matches
    ``.../Portal 2/portal2.exe``. Excluded rules win: if any excluded rule for
    game G matches a process, G is removed from that process's candidates.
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
            if rule_path is not None and rule_path != path:
                continue
            if rule_dir is not None and (path is None or not path.startswith(rule_dir + "/")):
                continue
            (excluded if rule.excluded else included).add(rule.game_id)
        return frozenset(included - excluded)


def load_matcher(conn: sqlite3.Connection) -> Matcher:
    return Matcher(list_rules(conn))
