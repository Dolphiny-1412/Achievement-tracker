"""Safe live SQLite backup, verified restore, and versioned JSON export.

Why SQLite's online backup API instead of ``shutil.copy``:
The tracker runs SQLite in WAL mode, where recent writes sit in the ``-wal``
sidecar file while the monitor and dashboard are running. Copying the ``.db``
file raw while open can produce a silently truncated or corrupt snapshot.
``sqlite3.Connection.backup()`` coordinates with SQLite's locking and produces
a consistent, standalone database file even while another connection is writing.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import uuid
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .db import SchemaTooNewError, connect, discover_migrations, migrate, schema_version
from .migration_lock import MigrationLock, MigrationLockError
from .timeutil import Clock, to_iso, utc_now

EXPORT_VERSION = 1
RECOVERY_STATE_FILENAME = ".migration_recovery_state.json"
CORE_MANIFEST_TABLES = (
    "games",
    "sessions",
    "achievements",
    "achievement_events",
    "achievement_unlocks",
    "game_platform_playtime",
    "game_runs",
)

# Win32 constants for safe handle checks and MoveFileExW
_WIN_GENERIC_READ = 0x80000000
_WIN_GENERIC_WRITE = 0x40000000
_WIN_SHARE_NONE = 0x00000000
_WIN_OPEN_EXISTING = 3
_WIN_FILE_ATTRIBUTE_NORMAL = 0x00000080
_WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WIN_MOVEFILE_REPLACE_EXISTING = 0x00000001
_WIN_MOVEFILE_WRITE_THROUGH = 0x00000008
_WIN_ERROR_FILE_NOT_FOUND = 2
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_ERROR_SHARING_VIOLATION = 32
_WIN_ERROR_LOCK_VIOLATION = 33
_WIN_ERROR_FILE_EXISTS = 80
_WIN_ERROR_ALREADY_EXISTS = 183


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


# -- Phase 1 Schema v23 Foundation: Verified Migration Backups & Recovery -----


class MigrationBackupError(BackupError):
    """Fail-closed migration backup error carrying the Rev 11 4-part error contract."""

    def __init__(
        self,
        *,
        cause: str,
        intended_backup_dir: str | Path,
        corrective_action: str,
        database_status: str = "unmodified",
    ) -> None:
        self.cause = cause
        self.intended_backup_dir = str(intended_backup_dir)
        self.corrective_action = corrective_action
        self.database_status = database_status
        super().__init__(
            f"Migration backup failed: {cause} | "
            f"Intended backup directory: {self.intended_backup_dir} | "
            f"Corrective action: {corrective_action} | "
            f"Database status: {database_status}"
        )


class MigrationRecoveryPendingError(BackupError):
    """Recovery sentinel blocks automatic startup migration until acknowledged or resumed."""


class MigrationRecoveryManualInterventionError(BackupError):
    """Authoritative recovery artifacts failed independent verification; manual intervention required."""


@dataclass(frozen=True)
class VerifiedMigrationBackupResult:
    source: Path
    backup_path: Path
    manifest_path: Path
    size_bytes: int
    sha256: str
    schema_version: int
    manifest: dict[str, Any]


@dataclass(frozen=True)
class MigrationRecoveryResult:
    backup_source: Path
    target_path: Path
    safety_backup: Path
    safety_manifest: Path
    safety_copy_mode: str
    schema_version: int
    recovery_state_path: Path
    reused_existing_artifacts: bool
    already_completed: bool


def _sqlite_ro_immutable_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro&immutable=1"


def _sqlite_ro_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_file(path: Path) -> None:
    try:
        with path.open("rb+") as f:
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        # Read-only or non-fsyncable handle; best-effort on Windows after close.
        pass


def _fsync_dir(directory: Path) -> None:
    if sys.platform == "win32":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _utc_compact_stamp(clock: Clock) -> str:
    dt = clock()
    return f"{dt:%Y%m%dT%H%M%S}{dt.microsecond // 1000:03d}Z"


def _win_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    k32.MoveFileExW.restype = wintypes.BOOL
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _atomic_move_no_replace(
    src_tmp: str | Path,
    dest_path: str | Path,
    *,
    max_attempts: int = 1000,
) -> Path:
    """Atomically finalize ``src_tmp`` onto ``dest_path`` without ever overwriting.

    Strictly for finalizing temporary backup/safety-copy/manifest files on the
    same volume — NEVER use to move an original live database as a substitute
    for copying it. If ``dest_path`` already exists, appends ``-1``, ``-2``, ...
    before the suffix until an unused slot succeeds atomically.
    """
    src = Path(src_tmp).resolve()
    dst = Path(dest_path).resolve()
    if not src.is_file():
        raise BackupError(f"temporary file does not exist: {src}")

    stem = dst.stem
    suffix = dst.suffix
    parent = dst.parent

    k32 = _win_kernel32() if sys.platform == "win32" else None

    for attempt in range(max_attempts):
        candidate = dst if attempt == 0 else parent / f"{stem}-{attempt}{suffix}"
        if sys.platform == "win32":
            assert k32 is not None
            ok = k32.MoveFileExW(str(src), str(candidate), 0)
            if ok:
                return candidate
            err = ctypes.get_last_error()
            if err in (_WIN_ERROR_ALREADY_EXISTS, _WIN_ERROR_FILE_EXISTS):
                continue
            raise OSError(err, f"MoveFileExW failed moving {src} -> {candidate} (Win32 error {err})")
        else:
            try:
                os.link(src, candidate)
            except FileExistsError:
                continue
            os.unlink(src)
            _fsync_dir(parent)
            return candidate

    raise BackupError(
        f"exhausted {max_attempts} non-overwriting filename attempts for {dst}"
    )


def _write_json_file_no_replace(data: dict[str, Any], dest_path: Path) -> Path:
    """Write JSON to a temp file, fsync, and finalize without replacing existing files."""
    tmp = dest_path.parent / f".{dest_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    payload = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        return _atomic_move_no_replace(tmp, dest_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _windows_check_exclusive_handle(path: Path) -> None:
    """Pre-destructive Windows check verifying no other process holds ``path`` open."""
    if sys.platform != "win32" or not path.exists():
        return
    k32 = _win_kernel32()
    handle = k32.CreateFileW(
        str(path),
        _WIN_GENERIC_READ | _WIN_GENERIC_WRITE,
        _WIN_SHARE_NONE,
        None,
        _WIN_OPEN_EXISTING,
        _WIN_FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle is not None and int(handle) != _WIN_INVALID_HANDLE_VALUE:
        k32.CloseHandle(handle)
        return
    err = ctypes.get_last_error()
    if err == _WIN_ERROR_FILE_NOT_FOUND:
        return
    if err in (_WIN_ERROR_SHARING_VIOLATION, _WIN_ERROR_LOCK_VIOLATION, _WIN_ERROR_ACCESS_DENIED):
        raise PermissionError(
            f"target database {path} is currently locked by another process (Win32 error {err})"
        )
    raise OSError(err, f"CreateFileW exclusive check failed on {path} (Win32 error {err})")


def _unlink_sidecar(sidecar_path: Path) -> bool:
    """Delete a WAL/SHM sidecar if present; return True if a file was removed."""
    if not sidecar_path.exists():
        return False
    sidecar_path.unlink()
    return True


def _replace_target_file(staged_path: Path, target_path: Path) -> None:
    """Same-volume replacement of ``target_path`` with verified ``staged_path``."""
    if sys.platform == "win32":
        k32 = _win_kernel32()
        flags = _WIN_MOVEFILE_REPLACE_EXISTING | _WIN_MOVEFILE_WRITE_THROUGH
        ok = k32.MoveFileExW(str(staged_path), str(target_path), flags)
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(
                err,
                f"MoveFileExW replacement failed for {target_path} (Win32 error {err})",
            )
    else:
        os.replace(staged_path, target_path)
        _fsync_dir(target_path.parent)


def compute_db_manifest(db_path: str | Path) -> dict[str, Any]:
    """Inspect a standalone SQLite database strictly read-only in isolation.

    Opens with ``?mode=ro&immutable=1`` so SQLite never mutates the file or
    touches/deletes WAL/SHM sidecars. Validates ``PRAGMA integrity_check`` and
    ``PRAGMA foreign_key_check``, and returns exact schema version, SHA-256,
    file size, core table row counts, and playtime sum.
    """
    p = Path(db_path).resolve()
    if not p.is_file():
        raise BackupError(f"database file does not exist: {p}")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(_sqlite_ro_immutable_uri(p), uri=True, timeout=5.0)
        _check_integrity(conn)
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_rows:
            raise BackupError(
                f"SQLite foreign_key_check failed ({len(fk_rows)} violation(s))"
            )
        ver = schema_version(conn)
        existing_tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        table_counts: dict[str, int] = {}
        for tbl in CORE_MANIFEST_TABLES:
            if tbl in existing_tables:
                table_counts[tbl] = int(
                    conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                )
        playtime_sum = 0.0
        if "game_platform_playtime" in existing_tables:
            raw_sum = conn.execute(
                "SELECT COALESCE(SUM(playtime_seconds), 0.0) FROM game_platform_playtime"
            ).fetchone()[0]
            playtime_sum = round(float(raw_sum), 6)
    except BackupError:
        raise
    except sqlite3.Error as exc:
        raise BackupError(f"isolated read-only verification failed for {p}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()

    return {
        "manifest_version": 1,
        "file_name": p.name,
        "size_bytes": p.stat().st_size,
        "sha256": _sha256_file(p),
        "user_version": ver,
        "sqlite_integrity_verified": True,
        "table_counts": table_counts,
        "playtime_seconds_sum": playtime_sum,
    }


def verify_standalone_backup(
    backup_path: str | Path,
    *,
    expected_version: int | None = None,
    manifest_path: str | Path | None = None,
) -> dict[str, Any]:
    """Verify a standalone backup read-only in isolation (and optionally against its manifest).

    Never deletes or alters ``-wal``/``-shm`` files to repair an incomplete backup.
    """
    p = Path(backup_path).resolve()
    manifest = compute_db_manifest(p)

    if expected_version is not None and int(manifest["user_version"]) != int(expected_version):
        raise BackupError(
            f"backup schema version mismatch for {p}: "
            f"expected {expected_version}, got {manifest['user_version']}"
        )

    if manifest_path is not None:
        mp = Path(manifest_path).resolve()
        if not mp.is_file():
            raise BackupError(f"backup manifest does not exist: {mp}")
        try:
            recorded = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BackupError(f"backup manifest {mp} is unreadable or corrupt: {exc}") from exc
        if not isinstance(recorded, dict):
            raise BackupError(f"backup manifest {mp} must be a JSON object")

        for key in ("sha256", "size_bytes", "user_version", "table_counts", "playtime_seconds_sum"):
            if key not in recorded:
                raise BackupError(f"backup manifest {mp} missing required field {key!r}")
            if recorded[key] != manifest[key]:
                raise BackupError(
                    f"backup manifest mismatch on {key!r} for {p}: "
                    f"recorded={recorded[key]!r}, actual={manifest[key]!r}"
                )

    return manifest


def create_verified_migration_backup(
    source_path: str | Path,
    backup_dir: str | Path,
    *,
    target_version: int = 23,
    clock: Clock = utc_now,
) -> VerifiedMigrationBackupResult:
    """Create and independently verify a non-overwriting pre-migration standalone backup.

    Strict fail-closed behaviour: if ``backup_dir`` cannot be created, written
    to, or verified, raises :class:`MigrationBackupError` with the 4-part error
    contract and leaves ``source_path`` completely unmodified (zero silent
    redirection to another directory).
    """
    src = Path(source_path).resolve()
    bdir = Path(backup_dir).resolve()
    if not src.is_file():
        raise MigrationBackupError(
            cause=f"source database does not exist: {src}",
            intended_backup_dir=bdir,
            corrective_action="verify the database path before retrying migration",
            database_status="unmodified",
        )

    # Probe/create backup directory fail-closed before touching anything
    try:
        bdir.mkdir(parents=True, exist_ok=True)
        probe = bdir / f".write-probe-{os.getpid()}-{uuid.uuid4().hex}.tmp"
        with probe.open("wb") as f:
            f.write(b"ok")
            f.flush()
            os.fsync(f.fileno())
        probe.unlink(missing_ok=True)
    except OSError as exc:
        raise MigrationBackupError(
            cause=f"backup directory is not writable or could not be created ({exc})",
            intended_backup_dir=bdir,
            corrective_action=(
                f"grant write permissions or free disk space at {bdir}, "
                "or pass an explicit writable backup directory override"
            ),
            database_status="unmodified",
        ) from exc

    stamp = _utc_compact_stamp(clock)
    candidate_db = bdir / f"pre_v{target_version}_migration_{stamp}.db"
    tmp_db = bdir / f".pre_v{target_version}_migration_{stamp}.{os.getpid()}.{uuid.uuid4().hex}.tmp"

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(_sqlite_ro_uri(src), uri=True, timeout=5.0)
        src_conn.execute("PRAGMA busy_timeout = 5000")
        dst_conn = sqlite3.connect(str(tmp_db), isolation_level=None)
        src_conn.backup(dst_conn)
    except (sqlite3.Error, OSError) as exc:
        if dst_conn is not None:
            dst_conn.close()
            dst_conn = None
        tmp_db.unlink(missing_ok=True)
        raise MigrationBackupError(
            cause=f"SQLite online backup failed ({exc})",
            intended_backup_dir=bdir,
            corrective_action="ensure the source database is accessible and backup storage has free space",
            database_status="unmodified",
        ) from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    _fsync_file(tmp_db)

    try:
        manifest = verify_standalone_backup(tmp_db)
        final_db = _atomic_move_no_replace(tmp_db, candidate_db)
        manifest["file_name"] = final_db.name
        manifest["created_at"] = to_iso(clock())
        manifest["source_path"] = str(src)
        manifest["target_version"] = int(target_version)

        manifest_dest = final_db.with_suffix(".manifest.json")
        final_manifest = _write_json_file_no_replace(manifest, manifest_dest)
        verified = verify_standalone_backup(
            final_db,
            expected_version=int(manifest["user_version"]),
            manifest_path=final_manifest,
        )
    except (BackupError, OSError, sqlite3.Error) as exc:
        tmp_db.unlink(missing_ok=True)
        raise MigrationBackupError(
            cause=f"backup verification or finalization failed ({exc})",
            intended_backup_dir=bdir,
            corrective_action=(
                f"check disk integrity and permissions at {bdir} and retry migration"
            ),
            database_status="unmodified",
        ) from exc

    return VerifiedMigrationBackupResult(
        source=src,
        backup_path=final_db,
        manifest_path=final_manifest,
        size_bytes=int(verified["size_bytes"]),
        sha256=str(verified["sha256"]),
        schema_version=int(verified["user_version"]),
        manifest=manifest,
    )


# -- Recovery Sentinel Helpers (<db_dir>/.migration_recovery_state.json) ------


def recovery_state_path(db_dir: str | Path) -> Path:
    return Path(db_dir).resolve() / RECOVERY_STATE_FILENAME


def read_recovery_state(db_dir: str | Path) -> dict[str, Any] | None:
    p = recovery_state_path(db_dir)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MigrationRecoveryManualInterventionError(
            f"recovery sentinel {p} is unreadable or corrupt: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise MigrationRecoveryManualInterventionError(
            f"recovery sentinel {p} is not a JSON object"
        )
    return data


def write_recovery_state_atomic(db_dir: str | Path, state: dict[str, Any]) -> Path:
    dst = recovery_state_path(db_dir)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dst)
        _fsync_dir(dst.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dst


def check_recovery_blocks_migration(db_dir: str | Path) -> None:
    """Fail closed if an unacknowledged or interrupted recovery sentinel exists."""
    state = read_recovery_state(db_dir)
    if state is None:
        return
    status = str(state.get("state") or "")
    acknowledged = bool(state.get("acknowledged", False))
    if status == "acknowledged" and acknowledged:
        return
    raise MigrationRecoveryPendingError(
        f"automatic migration is paused because recovery sentinel {recovery_state_path(db_dir)} "
        f"is in state {status!r} (acknowledged={acknowledged}); "
        "complete or acknowledge recovery before re-enabling migrations"
    )


def acknowledge_recovery_state(
    db_dir: str | Path,
    *,
    target_path: str | Path | None = None,
    expected_version: int = 22,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Mark a completed recovery as acknowledged so future migrations may proceed.

    Permitted ONLY when ``state == 'recovered_pending_acknowledgment'``.
    """
    state = read_recovery_state(db_dir)
    if state is None:
        raise BackupError(f"no recovery sentinel present in {Path(db_dir).resolve()}")
    if state.get("state") != "recovered_pending_acknowledgment":
        raise MigrationRecoveryPendingError(
            f"cannot acknowledge recovery while sentinel state is {state.get('state')!r} "
            "(must be 'recovered_pending_acknowledgment')"
        )
    if target_path is not None:
        verify_standalone_backup(
            target_path,
            expected_version=expected_version,
            manifest_path=state.get("backup_manifest"),
        )
    updated = dict(state)
    updated["state"] = "acknowledged"
    updated["acknowledged"] = True
    updated["acknowledged_at"] = to_iso(clock())
    write_recovery_state_atomic(db_dir, updated)
    return updated


# -- Dedicated Non-Destructive Migration Recovery (auto_migrate=False) --------


def _create_safety_copy_online(
    target: Path,
    sdir: Path,
    *,
    clock: Clock,
) -> tuple[Path, Path, dict[str, Any]]:
    """Create and independently verify a non-destructive safety copy of ``target``.

    ``target`` remains completely untouched in place throughout this operation.
    """
    sdir.mkdir(parents=True, exist_ok=True)
    stamp = _utc_compact_stamp(clock)
    candidate = sdir / f"pre_recovery_safety_{stamp}.db"
    tmp = sdir / f".pre_recovery_safety_{stamp}.{os.getpid()}.{uuid.uuid4().hex}.tmp"

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(_sqlite_ro_uri(target), uri=True, timeout=5.0)
        src_conn.execute("PRAGMA busy_timeout = 5000")
        dst_conn = sqlite3.connect(str(tmp), isolation_level=None)
        src_conn.backup(dst_conn)
    except BaseException:
        if dst_conn is not None:
            dst_conn.close()
            dst_conn = None
        tmp.unlink(missing_ok=True)
        raise
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    _fsync_file(tmp)
    try:
        manifest = verify_standalone_backup(tmp)
        final_safety = _atomic_move_no_replace(tmp, candidate)
        manifest["file_name"] = final_safety.name
        manifest["created_at"] = to_iso(clock())
        manifest["source_path"] = str(target)
        final_manifest = _write_json_file_no_replace(
            manifest, final_safety.with_suffix(".manifest.json")
        )
        verify_standalone_backup(
            final_safety,
            expected_version=int(manifest["user_version"]),
            manifest_path=final_manifest,
        )
        return final_safety, final_manifest, manifest
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _create_forensic_raw_safety_bundle(
    target: Path,
    sdir: Path,
    *,
    clock: Clock,
) -> tuple[Path, Path]:
    """Byte-copy a corrupt target (.db + -wal + -shm) into an exclusive directory."""
    sdir.mkdir(parents=True, exist_ok=True)
    stamp = _utc_compact_stamp(clock)
    bundle_dir: Path | None = None
    for attempt in range(1000):
        name = f"pre_recovery_raw_{stamp}" if attempt == 0 else f"pre_recovery_raw_{stamp}-{attempt}"
        cand = sdir / name
        try:
            os.mkdir(cand)
            bundle_dir = cand
            break
        except FileExistsError:
            continue
    if bundle_dir is None:
        raise BackupError(f"could not allocate unique forensic directory in {sdir}")

    files_meta: dict[str, dict[str, Any]] = {}
    for suffix_label, src_file in (
        ("db", target),
        ("wal", Path(f"{target}-wal")),
        ("shm", Path(f"{target}-shm")),
    ):
        if src_file.is_file():
            dst_file = bundle_dir / src_file.name
            shutil.copy2(src_file, dst_file)
            _fsync_file(dst_file)
            files_meta[suffix_label] = {
                "file_name": dst_file.name,
                "size_bytes": dst_file.stat().st_size,
                "sha256": _sha256_file(dst_file),
            }

    forensic_manifest = {
        "manifest_version": 1,
        "safety_copy_mode": "raw_forensic_copy",
        "sqlite_integrity_verified": False,
        "created_at": to_iso(clock()),
        "source_path": str(target),
        "files": files_meta,
    }
    manifest_path = _write_json_file_no_replace(
        forensic_manifest, bundle_dir / "forensic_manifest.json"
    )
    return bundle_dir, manifest_path


def _verify_recorded_safety_artifact(
    safety_path: Path,
    safety_manifest_path: Path,
    safety_copy_mode: str,
) -> None:
    """Independently verify a recorded safety copy (zero filename-only trust)."""
    if safety_copy_mode == "raw_forensic_copy":
        if not safety_path.is_dir() or not safety_manifest_path.is_file():
            raise BackupError(
                f"recorded forensic safety artifact missing: {safety_path} / {safety_manifest_path}"
            )
        recorded = json.loads(safety_manifest_path.read_text(encoding="utf-8"))
        if recorded.get("safety_copy_mode") != "raw_forensic_copy":
            raise BackupError("forensic manifest mode mismatch")
        for meta in recorded.get("files", {}).values():
            f = safety_path / meta["file_name"]
            if not f.is_file():
                raise BackupError(f"forensic safety file missing: {f}")
            if f.stat().st_size != meta["size_bytes"] or _sha256_file(f) != meta["sha256"]:
                raise BackupError(f"forensic safety file checksum mismatch: {f}")
        return

    verify_standalone_backup(safety_path, manifest_path=safety_manifest_path)


def _stage_verified_restore(
    backup_src: Path,
    target_dir: Path,
    *,
    expected_version: int,
    backup_manifest_path: Path | None,
    clock: Clock,
) -> Path:
    """Build and independently verify a staged restore temp file on ``target_dir``'s volume."""
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = _utc_compact_stamp(clock)
    staged = target_dir / f".restore-{stamp}.{os.getpid()}.{uuid.uuid4().hex}.restore-tmp"

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(_sqlite_ro_immutable_uri(backup_src), uri=True, timeout=5.0)
        dst_conn = sqlite3.connect(str(staged), isolation_level=None)
        src_conn.backup(dst_conn)
    except BaseException:
        if dst_conn is not None:
            dst_conn.close()
            dst_conn = None
        staged.unlink(missing_ok=True)
        raise
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    _fsync_file(staged)
    try:
        # Verify staged restore independently (SQLite integrity, FK, user_version,
        # row counts and playtime sum against backup_manifest if supplied).
        staged_manifest = verify_standalone_backup(staged, expected_version=expected_version)
        if backup_manifest_path is not None:
            recorded = json.loads(backup_manifest_path.read_text(encoding="utf-8"))
            for key in ("user_version", "table_counts", "playtime_seconds_sum"):
                if recorded.get(key) != staged_manifest.get(key):
                    raise BackupError(
                        f"staged restore parity mismatch on {key!r}: "
                        f"expected {recorded.get(key)!r}, got {staged_manifest.get(key)!r}"
                    )
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged


def _post_swap_verify(
    target: Path,
    *,
    expected_version: int,
    backup_manifest_path: Path | None,
) -> dict[str, Any]:
    """Post-swap isolated read-only verification of restored ``target``."""
    wal = Path(f"{target}-wal")
    shm = Path(f"{target}-shm")
    if wal.exists() or shm.exists():
        raise BackupError(
            f"stale WAL/SHM sidecars still exist after swap for {target}"
        )
    actual = verify_standalone_backup(target, expected_version=expected_version)
    if backup_manifest_path is not None:
        recorded = json.loads(backup_manifest_path.read_text(encoding="utf-8"))
        for key in ("user_version", "table_counts", "playtime_seconds_sum"):
            if recorded.get(key) != actual.get(key):
                raise BackupError(
                    f"post-swap parity mismatch on {key!r}: "
                    f"expected {recorded.get(key)!r}, got {actual.get(key)!r}"
                )
    return actual


def restore_migration_backup(
    backup_path: str | Path,
    target_path: str | Path,
    *,
    expected_version: int = 22,
    manifest_path: str | Path | None = None,
    safety_dir: str | Path | None = None,
    auto_migrate: bool = False,
    allow_corrupt_target_forensic_copy: bool = False,
    override_backup_source: bool = False,
    lock_timeout_seconds: float = 10.0,
    clock: Clock = utc_now,
) -> MigrationRecoveryResult:
    """Dedicated non-destructive migration recovery to a verified v22 backup.

    NEVER invokes ``migrate()`` (``auto_migrate`` MUST remain ``False``).
    Follows Plan 11 Section 6A:
    * Acquires OS-kernel exclusive ``MigrationLock`` first.
    * Inspects ``.migration_recovery_state.json`` and applies the 6-point
      independent artifact-verification & reuse protocol on interrupted retries.
    * Preserves ``target_path`` untouched in place while creating and
      independently verifying a separate safety copy.
    * Builds and verifies a staged ``.restore-tmp`` file on the target volume.
    * Persists a durable ``recovery_in_progress`` sentinel before entering
      non-atomic sequential ``-wal`` / ``-shm`` removal and target replacement.
    * Verifies ``target_path`` read-only in isolation post-swap and pauses
      automatic startup migrations (``recovered_pending_acknowledgment``) until
      explicitly acknowledged via :func:`acknowledge_recovery_state`.
    """
    if auto_migrate:
        raise ValueError("restore_migration_backup never invokes automatic migration (auto_migrate must be False)")

    backup_src = Path(backup_path).resolve()
    target = Path(target_path).resolve()
    if backup_src == target:
        raise BackupError("cannot restore a backup onto itself")

    b_manifest: Path | None = Path(manifest_path).resolve() if manifest_path is not None else None
    if b_manifest is None:
        inferred = backup_src.with_suffix(".manifest.json")
        if inferred.is_file():
            b_manifest = inferred

    sdir = Path(safety_dir).resolve() if safety_dir is not None else target.parent / "recovery_safety"
    wal_path = Path(f"{target}-wal")
    shm_path = Path(f"{target}-shm")

    with MigrationLock(target.parent, timeout_seconds=lock_timeout_seconds):
        sentinel = read_recovery_state(target.parent)
        reused_artifacts = False

        if sentinel is not None and not (
            sentinel.get("state") == "acknowledged" and sentinel.get("acknowledged") is True
        ):
            state_name = str(sentinel.get("state") or "")

            # --- Already recovered, awaiting explicit acknowledgment ---
            if state_name == "recovered_pending_acknowledgment":
                _post_swap_verify(
                    target,
                    expected_version=expected_version,
                    backup_manifest_path=(
                        Path(sentinel["backup_manifest"])
                        if sentinel.get("backup_manifest")
                        else b_manifest
                    ),
                )
                raise MigrationRecoveryPendingError(
                    "database is already in verified recovered v22 state; "
                    "acknowledge recovery before re-enabling migrations"
                )

            # --- Interrupted during destructive / swap window (6-Point Probe) ---
            if state_name == "recovery_in_progress":
                rec_backup = Path(str(sentinel.get("backup_source") or "")).resolve()
                rec_b_manifest = (
                    Path(sentinel["backup_manifest"]).resolve()
                    if sentinel.get("backup_manifest")
                    else b_manifest
                )
                rec_safety = Path(str(sentinel.get("safety_backup") or "")).resolve()
                rec_s_manifest = Path(str(sentinel.get("safety_manifest") or "")).resolve()
                rec_mode = str(sentinel.get("safety_copy_mode") or "sqlite_online_backup")
                rec_staged = (
                    Path(sentinel["staged_path"]).resolve()
                    if sentinel.get("staged_path")
                    else None
                )

                # Probe (1) & (2): Independent verification of authoritative safety_backup & backup_source
                if backup_src != rec_backup and not override_backup_source:
                    raise MigrationRecoveryManualInterventionError(
                        f"interrupted recovery recorded backup_source={rec_backup}, "
                        f"refusing unrequested substitution {backup_src} without override_backup_source=True"
                    )
                active_backup = backup_src if override_backup_source else rec_backup
                active_b_manifest = b_manifest if (override_backup_source and backup_src != rec_backup) else rec_b_manifest

                try:
                    _verify_recorded_safety_artifact(rec_safety, rec_s_manifest, rec_mode)
                    verify_standalone_backup(
                        active_backup,
                        expected_version=expected_version,
                        manifest_path=active_b_manifest,
                    )
                except (BackupError, OSError, json.JSONDecodeError) as exc:
                    raise MigrationRecoveryManualInterventionError(
                        f"authoritative recovery artifact failed independent verification: {exc}"
                    ) from exc

                reused_artifacts = True

                # Probe (4), (5), (6): Check if swap already completed cleanly
                staged_exists = rec_staged is not None and rec_staged.is_file()
                if not staged_exists and not wal_path.exists() and not shm_path.exists() and target.is_file():
                    try:
                        _post_swap_verify(
                            target,
                            expected_version=expected_version,
                            backup_manifest_path=active_b_manifest,
                        )
                    except BackupError:
                        pass
                    else:
                        final_state = dict(sentinel)
                        final_state["state"] = "recovered_pending_acknowledgment"
                        final_state["acknowledged"] = False
                        final_state["recovered_to_version"] = expected_version
                        final_state["recovered_at"] = to_iso(clock())
                        rpath = write_recovery_state_atomic(target.parent, final_state)
                        return MigrationRecoveryResult(
                            backup_source=active_backup,
                            target_path=target,
                            safety_backup=rec_safety,
                            safety_manifest=rec_s_manifest,
                            safety_copy_mode=rec_mode,
                            schema_version=expected_version,
                            recovery_state_path=rpath,
                            reused_existing_artifacts=True,
                            already_completed=True,
                        )

                # Probe (3): Verify existing staged_path or preserve & rebuild
                staged_ok = False
                if rec_staged is not None and rec_staged.is_file():
                    try:
                        st_m = verify_standalone_backup(rec_staged, expected_version=expected_version)
                        if active_b_manifest is not None:
                            rec_bm = json.loads(active_b_manifest.read_text(encoding="utf-8"))
                            for k in ("user_version", "table_counts", "playtime_seconds_sum"):
                                if rec_bm.get(k) != st_m.get(k):
                                    raise BackupError(f"staged parity mismatch on {k}")
                        staged_ok = True
                    except (BackupError, OSError, json.JSONDecodeError):
                        diag = rec_staged.with_name(
                            f"{rec_staged.name}.failed-{_utc_compact_stamp(clock)}"
                        )
                        _atomic_move_no_replace(rec_staged, diag)

                if staged_ok and rec_staged is not None:
                    staged_path = rec_staged
                else:
                    staged_path = _stage_verified_restore(
                        active_backup,
                        target.parent,
                        expected_version=expected_version,
                        backup_manifest_path=active_b_manifest,
                        clock=clock,
                    )
                    updated_sentinel = dict(sentinel)
                    if override_backup_source and backup_src != rec_backup:
                        history = list(updated_sentinel.get("override_history", []))
                        history.append(
                            {
                                "previous_backup_source": str(rec_backup),
                                "new_backup_source": str(active_backup),
                                "overridden_at": to_iso(clock()),
                            }
                        )
                        updated_sentinel["override_history"] = history
                        updated_sentinel["backup_source"] = str(active_backup)
                        updated_sentinel["backup_manifest"] = (
                            str(active_b_manifest) if active_b_manifest else None
                        )
                    updated_sentinel["staged_path"] = str(staged_path)
                    write_recovery_state_atomic(target.parent, updated_sentinel)
                    sentinel = updated_sentinel

                return _complete_destructive_swap_and_finalize(
                    target=target,
                    wal_path=wal_path,
                    shm_path=shm_path,
                    staged_path=staged_path,
                    active_backup=active_backup,
                    active_b_manifest=active_b_manifest,
                    safety_backup=rec_safety,
                    safety_manifest=rec_s_manifest,
                    safety_copy_mode=rec_mode,
                    sentinel=sentinel,
                    expected_version=expected_version,
                    reused_artifacts=True,
                    already_destructive=bool(sentinel.get("destructive_phase_entered", True)),
                    clock=clock,
                )

            # --- Failed post-swap verification recovery (R8) ---
            if state_name == "recovery_failed_post_verify":
                rec_backup = Path(str(sentinel.get("backup_source") or "")).resolve()
                rec_b_manifest = (
                    Path(sentinel["backup_manifest"]).resolve()
                    if sentinel.get("backup_manifest")
                    else b_manifest
                )
                rec_safety = Path(str(sentinel.get("safety_backup") or "")).resolve()
                rec_s_manifest = Path(str(sentinel.get("safety_manifest") or "")).resolve()
                rec_mode = str(sentinel.get("safety_copy_mode") or "sqlite_online_backup")

                if backup_src != rec_backup and not override_backup_source:
                    raise MigrationRecoveryManualInterventionError(
                        f"failed post-verify recovery recorded backup_source={rec_backup}, "
                        f"refusing unrequested substitution {backup_src} without override_backup_source=True"
                    )
                active_backup = backup_src if override_backup_source else rec_backup
                active_b_manifest = (
                    b_manifest
                    if (override_backup_source and backup_src != rec_backup)
                    else rec_b_manifest
                )

                try:
                    _verify_recorded_safety_artifact(rec_safety, rec_s_manifest, rec_mode)
                    verify_standalone_backup(
                        active_backup,
                        expected_version=expected_version,
                        manifest_path=active_b_manifest,
                    )
                except (BackupError, OSError, json.JSONDecodeError) as exc:
                    raise MigrationRecoveryManualInterventionError(
                        f"authoritative recovery artifact failed verification after post-verify failure: {exc}"
                    ) from exc

                if target.is_file():
                    diag_tmp = sdir / f".failed_post_verify.{os.getpid()}.{uuid.uuid4().hex}.tmp"
                    sdir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, diag_tmp)
                    _fsync_file(diag_tmp)
                    _atomic_move_no_replace(
                        diag_tmp, sdir / f"failed_post_verify_{_utc_compact_stamp(clock)}.db"
                    )

                staged_path = _stage_verified_restore(
                    active_backup,
                    target.parent,
                    expected_version=expected_version,
                    backup_manifest_path=active_b_manifest,
                    clock=clock,
                )
                sentinel_in_prog = dict(sentinel)
                if override_backup_source and backup_src != rec_backup:
                    history = list(sentinel_in_prog.get("override_history", []))
                    history.append(
                        {
                            "previous_backup_source": str(rec_backup),
                            "new_backup_source": str(active_backup),
                            "overridden_at": to_iso(clock()),
                        }
                    )
                    sentinel_in_prog["override_history"] = history
                    sentinel_in_prog["backup_source"] = str(active_backup)
                    sentinel_in_prog["backup_manifest"] = (
                        str(active_b_manifest) if active_b_manifest else None
                    )
                sentinel_in_prog["state"] = "recovery_in_progress"
                sentinel_in_prog["destructive_phase_entered"] = True
                sentinel_in_prog["staged_path"] = str(staged_path)
                write_recovery_state_atomic(target.parent, sentinel_in_prog)

                return _complete_destructive_swap_and_finalize(
                    target=target,
                    wal_path=wal_path,
                    shm_path=shm_path,
                    staged_path=staged_path,
                    active_backup=active_backup,
                    active_b_manifest=active_b_manifest,
                    safety_backup=rec_safety,
                    safety_manifest=rec_s_manifest,
                    safety_copy_mode=rec_mode,
                    sentinel=sentinel_in_prog,
                    expected_version=expected_version,
                    reused_artifacts=True,
                    already_destructive=True,
                    clock=clock,
                )

            # --- Previously aborted before touching target (R6 retry) ---
            if state_name == "recovery_aborted_target_untouched":
                verify_standalone_backup(
                    backup_src,
                    expected_version=expected_version,
                    manifest_path=b_manifest,
                )
                rec_safety = Path(str(sentinel.get("safety_backup") or "")).resolve()
                rec_s_manifest = Path(str(sentinel.get("safety_manifest") or "")).resolve()
                rec_mode = str(sentinel.get("safety_copy_mode") or "sqlite_online_backup")

                can_reuse_safety = False
                if rec_mode == "sqlite_online_backup":
                    try:
                        s_meta = verify_standalone_backup(rec_safety, manifest_path=rec_s_manifest)
                        if target.is_file():
                            # Check current live target (including WAL) via quick read-only query
                            cur_conn = sqlite3.connect(_sqlite_ro_uri(target), uri=True, timeout=5.0)
                            try:
                                cur_ver = schema_version(cur_conn)
                                cur_existing_tables = {
                                    str(r[0])
                                    for r in cur_conn.execute(
                                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                                    ).fetchall()
                                }
                                cur_counts = {
                                    tbl: int(cur_conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
                                    for tbl in CORE_MANIFEST_TABLES
                                    if tbl in cur_existing_tables
                                }
                                cur_playtime_sum = 0.0
                                if "game_platform_playtime" in cur_existing_tables:
                                    raw_sum = cur_conn.execute(
                                        "SELECT COALESCE(SUM(playtime_seconds), 0.0) FROM game_platform_playtime"
                                    ).fetchone()[0]
                                    cur_playtime_sum = round(float(raw_sum), 6)
                            finally:
                                cur_conn.close()
                            if (
                                cur_ver == s_meta["user_version"]
                                and cur_counts == s_meta["table_counts"]
                                and cur_playtime_sum == s_meta["playtime_seconds_sum"]
                            ):
                                can_reuse_safety = True
                    except (BackupError, OSError, sqlite3.Error, json.JSONDecodeError):
                        can_reuse_safety = False

                if can_reuse_safety:
                    safety_path, safety_manifest_path, safety_mode = rec_safety, rec_s_manifest, rec_mode
                    reused_artifacts = True
                else:
                    safety_path, safety_manifest_path, safety_mode = _create_target_safety_copy(
                        target,
                        sdir,
                        allow_corrupt_target_forensic_copy=allow_corrupt_target_forensic_copy,
                        clock=clock,
                    )

                staged_path = _stage_verified_restore(
                    backup_src,
                    target.parent,
                    expected_version=expected_version,
                    backup_manifest_path=b_manifest,
                    clock=clock,
                )
                new_sentinel = {
                    "state": "recovery_in_progress",
                    "destructive_phase_entered": False,
                    "recovered_to_version": expected_version,
                    "blocked_target_version": expected_version + 1,
                    "backup_source": str(backup_src),
                    "backup_manifest": str(b_manifest) if b_manifest else None,
                    "safety_backup": str(safety_path),
                    "safety_manifest": str(safety_manifest_path),
                    "safety_copy_mode": safety_mode,
                    "staged_path": str(staged_path),
                    "started_at": to_iso(clock()),
                    "acknowledged": False,
                }
                write_recovery_state_atomic(target.parent, new_sentinel)

                return _complete_destructive_swap_and_finalize(
                    target=target,
                    wal_path=wal_path,
                    shm_path=shm_path,
                    staged_path=staged_path,
                    active_backup=backup_src,
                    active_b_manifest=b_manifest,
                    safety_backup=safety_path,
                    safety_manifest=safety_manifest_path,
                    safety_copy_mode=safety_mode,
                    sentinel=new_sentinel,
                    expected_version=expected_version,
                    reused_artifacts=reused_artifacts,
                    already_destructive=False,
                    clock=clock,
                )

            # Fail closed on any unknown, malformed, or unsupported sentinel state
            raise MigrationRecoveryManualInterventionError(
                f"recovery sentinel {recovery_state_path(target.parent)} has an unknown, "
                f"malformed, or unsupported state {sentinel.get('state')!r} "
                f"(acknowledged={sentinel.get('acknowledged')!r}); "
                "refusing to fall through to fresh recovery. Target database, sidecars, "
                "and sentinel were left untouched — inspect the sentinel and backup/safety "
                "artifacts manually before retrying recovery."
            )

        # --- Fresh Recovery (Steps 2 -> 8) ---
        # Step 2: Independently verify backup_path BEFORE touching anything
        verify_standalone_backup(
            backup_src,
            expected_version=expected_version,
            manifest_path=b_manifest,
        )

        # Step 3: Non-destructive safety copy (target stays completely untouched in place)
        safety_path, safety_manifest_path, safety_mode = _create_target_safety_copy(
            target,
            sdir,
            allow_corrupt_target_forensic_copy=allow_corrupt_target_forensic_copy,
            clock=clock,
        )

        # Step 4: Build & independently verify staged .restore-tmp
        staged_path = _stage_verified_restore(
            backup_src,
            target.parent,
            expected_version=expected_version,
            backup_manifest_path=b_manifest,
            clock=clock,
        )

        # Step 5: Write durable recovery_in_progress sentinel BEFORE any destructive step
        new_sentinel = {
            "state": "recovery_in_progress",
            "destructive_phase_entered": False,
            "recovered_to_version": expected_version,
            "blocked_target_version": expected_version + 1,
            "backup_source": str(backup_src),
            "backup_manifest": str(b_manifest) if b_manifest else None,
            "safety_backup": str(safety_path),
            "safety_manifest": str(safety_manifest_path),
            "safety_copy_mode": safety_mode,
            "staged_path": str(staged_path),
            "started_at": to_iso(clock()),
            "acknowledged": False,
        }
        write_recovery_state_atomic(target.parent, new_sentinel)

        return _complete_destructive_swap_and_finalize(
            target=target,
            wal_path=wal_path,
            shm_path=shm_path,
            staged_path=staged_path,
            active_backup=backup_src,
            active_b_manifest=b_manifest,
            safety_backup=safety_path,
            safety_manifest=safety_manifest_path,
            safety_copy_mode=safety_mode,
            sentinel=new_sentinel,
            expected_version=expected_version,
            reused_artifacts=False,
            already_destructive=False,
            clock=clock,
        )


def _create_target_safety_copy(
    target: Path,
    sdir: Path,
    *,
    allow_corrupt_target_forensic_copy: bool,
    clock: Clock,
) -> tuple[Path, Path, str]:
    """Create verified online safety copy (or forensic raw bundle if explicitly allowed)."""
    if not target.is_file():
        raise BackupError(f"target database does not exist for safety copy: {target}")
    try:
        safety_path, safety_manifest_path, _ = _create_safety_copy_online(
            target, sdir, clock=clock
        )
        return safety_path, safety_manifest_path, "sqlite_online_backup"
    except (sqlite3.Error, BackupError) as exc:
        if not allow_corrupt_target_forensic_copy:
            raise BackupError(
                f"safety copy failed for {target} (target left untouched in place; "
                f"pass allow_corrupt_target_forensic_copy=True for raw forensic copy): {exc}"
            ) from exc
        bundle_dir, forensic_manifest = _create_forensic_raw_safety_bundle(
            target, sdir, clock=clock
        )
        return bundle_dir, forensic_manifest, "raw_forensic_copy"


def _complete_destructive_swap_and_finalize(
    *,
    target: Path,
    wal_path: Path,
    shm_path: Path,
    staged_path: Path,
    active_backup: Path,
    active_b_manifest: Path | None,
    safety_backup: Path,
    safety_manifest: Path,
    safety_copy_mode: str,
    sentinel: dict[str, Any],
    expected_version: int,
    reused_artifacts: bool,
    already_destructive: bool,
    clock: Clock,
) -> MigrationRecoveryResult:
    # Step 6a: Pre-destructive exclusive handle check (before deleting any sidecar)
    if not already_destructive:
        try:
            _windows_check_exclusive_handle(target)
        except OSError as exc:
            staged_path.unlink(missing_ok=True)
            aborted = dict(sentinel)
            aborted["state"] = "recovery_aborted_target_untouched"
            aborted["destructive_phase_entered"] = False
            aborted["staged_path"] = None
            aborted["aborted_at"] = to_iso(clock())
            aborted["abort_error"] = str(exc)
            write_recovery_state_atomic(target.parent, aborted)
            raise BackupError(
                f"recovery aborted before modifying target (target and sidecars untouched): {exc}"
            ) from exc

    # Mark destructive_phase_entered = True immediately before attempting sidecar deletion
    in_destructive = dict(sentinel)
    in_destructive["state"] = "recovery_in_progress"
    in_destructive["destructive_phase_entered"] = True
    write_recovery_state_atomic(target.parent, in_destructive)

    # Step 6b: Sequential non-atomic deletion of -wal then -shm
    wal_existed_before = wal_path.exists()
    try:
        _unlink_sidecar(wal_path)
    except OSError as exc:
        if not already_destructive and wal_existed_before and wal_path.exists():
            # Sub-case 6b-i: -wal deletion failed BEFORE removing anything -> target untouched
            staged_path.unlink(missing_ok=True)
            aborted = dict(sentinel)
            aborted["state"] = "recovery_aborted_target_untouched"
            aborted["destructive_phase_entered"] = False
            aborted["staged_path"] = None
            aborted["aborted_at"] = to_iso(clock())
            aborted["abort_error"] = str(exc)
            write_recovery_state_atomic(target.parent, aborted)
            raise BackupError(
                f"recovery aborted before deleting WAL sidecar (target untouched): {exc}"
            ) from exc
        raise BackupError(
            f"WAL sidecar removal failed during destructive phase; "
            f"resume from authoritative safety_backup={safety_backup} / backup={active_backup}: {exc}"
        ) from exc

    try:
        _unlink_sidecar(shm_path)
    except OSError as exc:
        # Sub-case 6b-ii: PARTIAL SIDECAR DELETION (-wal already removed, -shm failed!)
        # Leave sentinel in recovery_in_progress (destructive_phase_entered=True) and
        # keep verified safety_backup, backup_source, and staged_path untouched!
        raise BackupError(
            f"partial sidecar deletion (-wal removed, -shm unlink failed: {exc}); "
            f"target_path is now incomplete and MUST NOT be treated as original DB; "
            f"resume recovery from authoritative safety_backup={safety_backup} and backup={active_backup}"
        ) from exc

    # Step 6c: Same-volume target replacement
    try:
        _replace_target_file(staged_path, target)
    except OSError as exc:
        raise BackupError(
            f"target replacement failed after sidecar removal ({exc}); "
            f"target_path is incomplete — resume from authoritative safety_backup={safety_backup} and backup={active_backup}"
        ) from exc

    # Step 7: Post-swap isolated read-only verification
    try:
        _post_swap_verify(
            target,
            expected_version=expected_version,
            backup_manifest_path=active_b_manifest,
        )
    except (BackupError, OSError, sqlite3.Error) as exc:
        failed_state = dict(in_destructive)
        failed_state["state"] = "recovery_failed_post_verify"
        failed_state["post_verify_error"] = str(exc)
        failed_state["failed_at"] = to_iso(clock())
        write_recovery_state_atomic(target.parent, failed_state)
        raise BackupError(
            f"post-swap verification failed ({exc}); "
            f"authoritative sources preserved at safety_backup={safety_backup} and backup={active_backup}"
        ) from exc

    # Step 8: Finalize recovery sentinel (recovered_pending_acknowledgment, acknowledged=False)
    done_state = dict(in_destructive)
    done_state["state"] = "recovered_pending_acknowledgment"
    done_state["acknowledged"] = False
    done_state["recovered_to_version"] = expected_version
    done_state["recovered_at"] = to_iso(clock())
    rpath = write_recovery_state_atomic(target.parent, done_state)

    return MigrationRecoveryResult(
        backup_source=active_backup,
        target_path=target,
        safety_backup=safety_backup,
        safety_manifest=safety_manifest,
        safety_copy_mode=safety_copy_mode,
        schema_version=expected_version,
        recovery_state_path=rpath,
        reused_existing_artifacts=reused_artifacts,
        already_completed=False,
    )
