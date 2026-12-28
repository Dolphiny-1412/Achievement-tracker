"""Phase 1 tests for verified standalone migration backups, collisions & concurrency."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from achievement_tracker import backup
from achievement_tracker.db import open_database
from achievement_tracker.registry import add_game
from achievement_tracker.timeutil import to_iso


def _make_populated_v22_wal_db(db_path: Path) -> Path:
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Elden Ring")
        conn.execute(
            "INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at) "
            "VALUES (?, 'steam', 7200.5, ?)",
            (gid, to_iso(datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc))),
        )
    finally:
        conn.close()
    return db_path


def test_create_and_verify_standalone_migration_backup(tmp_path: Path, clock) -> None:
    db = _make_populated_v22_wal_db(tmp_path / "space dir" / "tracker.db")
    bdir = tmp_path / "backups"

    res = backup.create_verified_migration_backup(db, bdir, target_version=23, clock=clock)
    assert res.backup_path.is_file()
    assert res.manifest_path.is_file()
    assert res.backup_path.parent == bdir.resolve()
    assert res.backup_path.name == "pre_v23_migration_20260101T120000000Z.db"
    assert res.manifest_path.name == "pre_v23_migration_20260101T120000000Z.manifest.json"
    assert res.schema_version == 22
    assert res.manifest["table_counts"]["games"] == 1
    assert res.manifest["playtime_seconds_sum"] == 7200.5

    # Re-verify read-only in isolation against manifest
    verified = backup.verify_standalone_backup(
        res.backup_path, expected_version=22, manifest_path=res.manifest_path
    )
    assert verified["sha256"] == res.sha256

    # Wrong expected version fails closed
    with pytest.raises(backup.BackupError, match="schema version mismatch"):
        backup.verify_standalone_backup(res.backup_path, expected_version=23)

    # Tampered manifest fails closed
    tampered = json.loads(res.manifest_path.read_text(encoding="utf-8"))
    tampered["playtime_seconds_sum"] = 9999.0
    res.manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(backup.BackupError, match="manifest mismatch"):
        backup.verify_standalone_backup(
            res.backup_path, expected_version=22, manifest_path=res.manifest_path
        )


def test_migration_backup_fails_closed_with_four_part_error_on_unwritable_dir(
    tmp_path: Path, clock
) -> None:
    db = _make_populated_v22_wal_db(tmp_path / "tracker.db")
    before_bytes = db.read_bytes()

    # Point backup_dir at an existing regular file so mkdir/write fails deterministically on Windows & POSIX
    blocked_dir = tmp_path / "cannot_create_dir"
    blocked_dir.write_text("not a directory", encoding="utf-8")

    with pytest.raises(backup.MigrationBackupError) as exc_info:
        backup.create_verified_migration_backup(db, blocked_dir, target_version=23, clock=clock)

    err = exc_info.value
    assert err.cause
    assert str(blocked_dir.resolve()) in err.intended_backup_dir
    assert err.corrective_action
    assert err.database_status == "unmodified"
    # Confirm zero silent redirection and zero DB mutation
    assert db.read_bytes() == before_bytes


def test_atomic_move_no_replace_handles_filename_collisions(tmp_path: Path, clock) -> None:
    db = _make_populated_v22_wal_db(tmp_path / "tracker.db")
    bdir = tmp_path / "backups"

    r1 = backup.create_verified_migration_backup(db, bdir, target_version=23, clock=clock)
    r1_bytes = r1.backup_path.read_bytes()

    # Same exact frozen UTC millisecond timestamp -> MUST NOT overwrite r1!
    r2 = backup.create_verified_migration_backup(db, bdir, target_version=23, clock=clock)
    r3 = backup.create_verified_migration_backup(db, bdir, target_version=23, clock=clock)

    assert r1.backup_path.name == "pre_v23_migration_20260101T120000000Z.db"
    assert r2.backup_path.name == "pre_v23_migration_20260101T120000000Z-1.db"
    assert r3.backup_path.name == "pre_v23_migration_20260101T120000000Z-2.db"
    assert len({r1.manifest_path, r2.manifest_path, r3.manifest_path}) == 3
    assert r1.backup_path.read_bytes() == r1_bytes


def test_concurrent_backup_creation_same_timestamp_produces_two_intact_files(
    tmp_path: Path,
) -> None:
    """Two concurrent subprocesses targeting the exact same UTC ms produce 2 intact backups with 0 overwrites."""
    db = _make_populated_v22_wal_db(tmp_path / "tracker.db")
    bdir = tmp_path / "backups"
    bdir.mkdir()

    worker = """
import sys
from datetime import datetime, timezone
from achievement_tracker.backup import create_verified_migration_backup

db_path, backup_dir = sys.argv[1], sys.argv[2]
fixed = lambda: datetime(2026, 6, 1, 8, 0, 0, tzinfo=timezone.utc)
res = create_verified_migration_backup(db_path, backup_dir, target_version=23, clock=fixed)
print(str(res.backup_path), flush=True)
"""
    p1 = subprocess.Popen(
        [sys.executable, "-c", worker, str(db), str(bdir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker, str(db), str(bdir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out1, err1 = p1.communicate(timeout=20)
    out2, err2 = p2.communicate(timeout=20)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2

    path1 = Path(out1.strip())
    path2 = Path(out2.strip())
    assert path1 != path2
    assert path1.is_file() and path2.is_file()
    backup.verify_standalone_backup(path1, expected_version=22, manifest_path=path1.with_suffix(".manifest.json"))
    backup.verify_standalone_backup(path2, expected_version=22, manifest_path=path2.with_suffix(".manifest.json"))


def test_verify_standalone_backup_rejects_corrupt_file_without_deleting_sidecars(
    tmp_path: Path,
) -> None:
    bad = tmp_path / "corrupt.db"
    bad.write_bytes(b"not a valid sqlite database" * 10)
    wal = Path(f"{bad}-wal")
    wal.write_bytes(b"sidecar")

    with pytest.raises(backup.BackupError):
        backup.verify_standalone_backup(bad)
    # Sidecar MUST NOT be deleted to "repair" a backup
    assert wal.is_file()
