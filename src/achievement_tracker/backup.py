"""Safe live SQLite backup, verified restore, and versioned JSON export.

Why SQLite's online backup API instead of ``shutil.copy``:
The tracker runs SQLite in WAL mode, where recent writes sit in the ``-wal``
sidecar file while the monitor and dashboard are running. Copying the ``.db``
file raw while open can produce a silently truncated or corrupt snapshot.
``sqlite3.Connection.backup()`` coordinates with SQLite's locking and produces
a consistent, standalone database file even while another connection is writing.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .db import SchemaTooNewError, connect, discover_migrations, migrate, schema_version
from .timeutil import Clock, to_iso, utc_now

EXPORT_VERSION = 1


class BackupError(RuntimeError):
    """Backup, restore, or export could not be completed safely."""


@dataclass(frozen=True)
class BackupResult:
    source: Path
    destination: Path
    size_bytes: int
    schema_version: int


@dataclass(frozen=True)
class RestoreResult:
    source: Path
    target: Path
    safety_backup: Path | None
    schema_version: int


def _check_integrity(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    if len(rows) != 1 or str(rows[0][0]).lower() != "ok":
        details = "; ".join(str(r[0]) for r in rows[:5])
        raise BackupError(f"SQLite integrity check failed: {details}")


def backup_database(source_path: str | Path, dest_path: str | Path) -> BackupResult:
    """Create a consistent standalone backup using SQLite's online backup API.

    Writes to a temporary sibling file first, runs ``PRAGMA integrity_check``
    on the snapshot, closes all handles, and atomically replaces ``dest_path``.
    """
    src = Path(source_path).resolve()
    dst = Path(dest_path).resolve()
    if not src.is_file():
        raise BackupError(f"source database does not exist: {src}")
    if src == dst:
        raise BackupError("backup destination must be different from the live database")

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp-{os.getpid()}")
    if tmp.exists():
        tmp.unlink()

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    version = 0
    try:
        src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=5.0)
        src_conn.execute("PRAGMA busy_timeout = 5000")
        version = schema_version(src_conn)

        dst_conn = sqlite3.connect(str(tmp), isolation_level=None)
        src_conn.backup(dst_conn)
        _check_integrity(dst_conn)
    except (sqlite3.Error, OSError) as exc:
        if dst_conn is not None:
            dst_conn.close()
            dst_conn = None
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise BackupError(f"backup failed: {exc}") from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    os.replace(tmp, dst)
    return BackupResult(
        source=src,
        destination=dst,
        size_bytes=dst.stat().st_size,
        schema_version=version,
    )


def restore_database(
    backup_path: str | Path,
    target_path: str | Path,
    *,
    safety_backup: bool = True,
    clock: Clock = utc_now,
) -> RestoreResult:
    """Verify a backup and restore it into ``target_path`` via online backup.

    Refuses corrupt files, empty/non-tracker databases (``user_version < 1``),
    and databases newer than this app supports. When ``target_path`` already
    exists and ``safety_backup`` is True, saves a timestamped pre-restore
    backup alongside it first.
    """
    src = Path(backup_path).resolve()
    dst = Path(target_path).resolve()
    if not src.is_file():
        raise BackupError(f"backup file does not exist: {src}")
    if src == dst:
        raise BackupError("cannot restore a database onto itself")

    latest = discover_migrations()[-1][0]
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=5.0)
        _check_integrity(src_conn)
        ver = schema_version(src_conn)
        if ver < 1:
            raise BackupError(f"backup file is not a tracker database (schema version {ver})")
        if ver > latest:
            raise SchemaTooNewError(
                f"backup schema version {ver} is newer than this app supports ({latest})"
            )

        safety_path: Path | None = None
        if safety_backup and dst.is_file():
            stamp = clock().strftime("%Y%m%d-%H%M%S")
            safety_path = dst.with_name(f"{dst.stem}.pre-restore-{stamp}{dst.suffix}")
            backup_database(dst, safety_path)

        dst.parent.mkdir(parents=True, exist_ok=True)
        dst_conn = connect(dst)
        src_conn.backup(dst_conn)
        _check_integrity(dst_conn)
        final_version = migrate(dst_conn)
    except SchemaTooNewError:
        raise
    except BackupError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"restore failed: {exc}") from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    return RestoreResult(
        source=src,
        target=dst,
        safety_backup=safety_path,
        schema_version=final_version,
    )


# -- Versioned JSON export ----------------------------------------------------


def export_snapshot(conn: sqlite3.Connection, *, clock: Clock = utc_now) -> dict[str, Any]:
    """Build a versioned, portable JSON snapshot of the database (no secrets)."""
    games_rows = conn.execute("SELECT id, name, created_at FROM games ORDER BY id").fetchall()
    aliases_by_game: dict[int, list[str]] = {}
    for r in conn.execute("SELECT game_id, alias FROM game_aliases ORDER BY id"):
        aliases_by_game.setdefault(int(r["game_id"]), []).append(r["alias"])

    rules_by_game: dict[int, list[dict[str, Any]]] = {}
    for r in conn.execute(
        """
        SELECT id, game_id, process_name, exe_path, install_dir, excluded, created_at
        FROM game_executables ORDER BY id
        """
    ):
        rules_by_game.setdefault(int(r["game_id"]), []).append(
            {
                "id": int(r["id"]),
                "process_name": r["process_name"],
                "exe_path": r["exe_path"],
                "install_dir": r["install_dir"],
                "excluded": bool(r["excluded"]),
                "created_at": r["created_at"],
            }
        )

    games = [
        {
            "id": int(g["id"]),
            "name": g["name"],
            "created_at": g["created_at"],
            "aliases": aliases_by_game.get(int(g["id"]), []),
            "executables": rules_by_game.get(int(g["id"]), []),
        }
        for g in games_rows
    ]

    sessions = [
        {
            "id": int(r["id"]),
            "game_id": int(r["game_id"]),
            "started_at": r["started_at"],
            "ended_at": r["ended_at"],
            "last_seen_at": r["last_seen_at"],
            "end_reason": r["end_reason"],
            "pid": r["pid"],
            "process_create_time": r["process_create_time"],
        }
        for r in conn.execute(
            """
            SELECT id, game_id, started_at, ended_at, last_seen_at, end_reason, pid, process_create_time
            FROM sessions ORDER BY id
            """
        )
    ]

    achievements = [
        {
            "id": int(r["id"]),
            "game_id": int(r["game_id"]) if r["game_id"] is not None else None,
            "key": r["key"],
            "title": r["title"],
            "description": r["description"],
            "source": r["source"],
            "created_at": r["created_at"],
        }
        for r in conn.execute(
            "SELECT id, game_id, key, title, description, source, created_at FROM achievements ORDER BY id"
        )
    ]

    events = [
        {
            "id": int(r["id"]),
            "idempotency_key": r["idempotency_key"],
            "game_id": int(r["game_id"]) if r["game_id"] is not None else None,
            "event_type": r["event_type"],
            "source": r["source"],
            "payload": json.loads(r["payload"]),
            "occurred_at": r["occurred_at"],
            "received_at": r["received_at"],
        }
        for r in conn.execute(
            """
            SELECT id, idempotency_key, game_id, event_type, source, payload, occurred_at, received_at
            FROM achievement_events ORDER BY id
            """
        )
    ]

    unlocks = [
        {
            "achievement_id": int(r["achievement_id"]),
            "unlocked_at": r["unlocked_at"],
            "verification_level": r["verification_level"],
            "origin": r["origin"],
            "event_id": int(r["event_id"]) if r["event_id"] is not None else None,
            "recorded_at": r["recorded_at"],
        }
        for r in conn.execute(
            """
            SELECT achievement_id, unlocked_at, verification_level, origin, event_id, recorded_at
            FROM achievement_unlocks ORDER BY achievement_id
            """
        )
    ]

    return {
        "export_version": EXPORT_VERSION,
        "schema_version": schema_version(conn),
        "exported_at": to_iso(clock()),
        "games": games,
        "sessions": sessions,
        "achievements": achievements,
        "achievement_events": events,
        "achievement_unlocks": unlocks,
    }


def write_export_json(
    conn: sqlite3.Connection, dest_path: str | Path, *, clock: Clock = utc_now
) -> Path:
    """Write a versioned JSON export atomically."""
    dst = Path(dest_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    snapshot = export_snapshot(conn, clock=clock)
    tmp = dst.with_name(f".{dst.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, dst)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise BackupError(f"export failed: {exc}") from exc
    return dst
