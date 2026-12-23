"""SQLite connection and schema migrations.

Why this design:

* Connections run in autocommit mode (``isolation_level=None``) and callers
  open explicit transactions with :func:`transaction`. Python's legacy
  implicit-transaction behaviour is easy to get wrong (it silently commits
  before some statements), and correctness here depends on knowing exactly
  where a transaction starts and ends.
* The schema version lives in ``PRAGMA user_version``. Each numbered
  migration file runs inside one transaction together with the version bump,
  so a failing migration leaves the database exactly as it was.
* A database written by a newer version of the app is refused rather than
  "best-effort" opened: an old binary on a USB stick must not corrupt data
  created by a newer one.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


class MigrationError(RuntimeError):
    """A migration file is malformed or failed to apply."""


class SchemaTooNewError(RuntimeError):
    """The database was created by a newer version of the application."""


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database with the settings every connection must have.

    ``foreign_keys`` is per-connection in SQLite and defaults to OFF, so it
    is switched on here rather than trusted to the schema. WAL lets the
    dashboard read while the monitor writes. ``busy_timeout`` avoids
    spurious "database is locked" errors when both touch the file at once.
    """
    target = str(path)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30.0, isolation_level=None, check_same_thread=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if target != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block inside ``BEGIN IMMEDIATE`` ... ``COMMIT``; roll back on error.

    IMMEDIATE takes the write lock up front, so two writers fail fast at
    BEGIN instead of deadlocking halfway through. Nested use joins the outer
    transaction instead of starting a new one.
    """
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[tuple[int, Path]]:
    """Return ``(version, path)`` pairs, validating names and numbering.

    Numbers must start at 1 and be contiguous, so a missing or duplicated
    file is caught here instead of producing a half-built schema.
    """
    found: list[tuple[int, Path]] = []
    for path in sorted(directory.glob("*.sql")):
        match = _MIGRATION_NAME.match(path.name)
        if not match:
            raise MigrationError(f"badly named migration file: {path.name}")
        found.append((int(match.group(1)), path))
    found.sort()
    expected = list(range(1, len(found) + 1))
    if [v for v, _ in found] != expected:
        raise MigrationError(
            f"migration numbers must be contiguous from 001, got {[v for v, _ in found]}"
        )
    return found


def migrate(conn: sqlite3.Connection, directory: Path = MIGRATIONS_DIR) -> int:
    """Apply every pending migration and return the resulting schema version."""
    migrations = discover_migrations(directory)
    latest = migrations[-1][0] if migrations else 0
    current = schema_version(conn)
    if current > latest:
        raise SchemaTooNewError(
            f"database schema version {current} is newer than this app supports ({latest})"
        )
    for version, path in migrations:
        if version <= current:
            continue
        _apply(conn, version, path)
    return schema_version(conn)


def _apply(conn: sqlite3.Connection, version: int, path: Path) -> None:
    # executescript() cannot run inside a Python-managed transaction, so the
    # BEGIN/COMMIT are part of the script itself; on failure the transaction
    # is still open and is rolled back here.
    sql = path.read_text(encoding="utf-8")
    script = f"BEGIN IMMEDIATE;\n{sql}\n;\nPRAGMA user_version = {version};\nCOMMIT;"
    try:
        conn.executescript(script)
    except sqlite3.Error as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise MigrationError(f"migration {path.name} failed: {exc}") from exc


def open_database(path: str | Path) -> sqlite3.Connection:
    """Connect and bring the schema up to date; the normal entry point."""
    conn = connect(path)
    try:
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn
