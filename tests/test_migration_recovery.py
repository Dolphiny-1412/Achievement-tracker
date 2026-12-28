"""Phase 1 complete R1–R11 recovery failure-injection test suite (auto_migrate=False)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from achievement_tracker import backup
from achievement_tracker.db import open_database, schema_version
from achievement_tracker.migration_lock import MigrationLockError
from achievement_tracker.registry import add_game
from achievement_tracker.timeutil import to_iso


def _create_v22_with_backup(tmp_path: Path, clock) -> tuple[Path, backup.VerifiedMigrationBackupResult]:
    db_path = tmp_path / "live" / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Hollow Knight", clock=clock)
        conn.execute(
            "INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at) "
            "VALUES (?, 'steam', 3600.0, ?)",
            (gid, to_iso(clock())),
        )
    finally:
        conn.close()

    verified_backup = backup.create_verified_migration_backup(
        db_path, tmp_path / "backups", target_version=23, clock=clock
    )
    return db_path, verified_backup


def _create_live_wal_state(db_path: Path, clock) -> sqlite3.Connection:
    """Write extra data into ``db_path`` in WAL mode without checkpointing so -wal/-shm exist."""
    conn = open_database(db_path)
    # Disable auto-checkpoint so frames sit in -wal
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    gid2 = add_game(conn, "Celeste Post-Backup", clock=clock)
    conn.execute(
        "INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at) "
        "VALUES (?, 'steam', 1800.0, ?)",
        (gid2, to_iso(clock())),
    )
    assert Path(f"{db_path}-wal").is_file()
    return conn


def _create_uncheckpointed_wal_files_then_detach(db_path: Path, clock) -> None:
    """Leave live data in ``db_path`` with real -wal/-shm files on disk and no open lock."""
    conn = open_database(db_path)
    try:
        gid2 = add_game(conn, "Celeste Uncheckpointed", clock=clock)
        conn.execute(
            "INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at) "
            "VALUES (?, 'steam', 1800.0, ?)",
            (gid2, to_iso(clock())),
        )
    finally:
        conn.close()
    # Keep deterministic sidecar files present to exercise WAL/SHM cleanup stages
    wal = Path(f"{db_path}-wal")
    shm = Path(f"{db_path}-shm")
    if not wal.exists():
        wal.write_bytes(b"")
    if not shm.exists():
        shm.write_bytes(b"")


def test_restore_migration_backup_rejects_auto_migrate_true(tmp_path: Path, clock) -> None:
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    with pytest.raises(ValueError, match="auto_migrate must be False"):
        backup.restore_migration_backup(
            bres.backup_path, db_path, auto_migrate=True, clock=clock
        )


def test_r1_safety_copy_preserves_target_in_place_and_never_calls_migrate(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: Safety copy preserves live WAL target in place, captures WAL frames, and never calls migrate()."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)

    # Write uncheckpointed WAL data, close handle cleanly only after capturing WAL presence
    wal_conn = _create_live_wal_state(db_path, clock)
    # Create safety copy while WAL exists (verifying target stays untouched at its path)
    seen_target_during_safety: list[bool] = []
    orig_online = backup._create_safety_copy_online

    def spy_online(target: Path, sdir: Path, *, clock):
        seen_target_during_safety.append(target.is_file())
        res = orig_online(target, sdir, clock=clock)
        seen_target_during_safety.append(target.is_file())
        # Close active WAL writer right after safety copy so Step 6 exclusive check passes
        wal_conn.close()
        return res

    def forbid_migrate(*args, **kwargs):
        raise AssertionError("restore_migration_backup MUST NEVER call migrate()")

    monkeypatch.setattr(backup, "_create_safety_copy_online", spy_online)
    monkeypatch.setattr(backup, "migrate", forbid_migrate)

    res = backup.restore_migration_backup(
        bres.backup_path, db_path, expected_version=22, manifest_path=bres.manifest_path, clock=clock
    )
    assert seen_target_during_safety == [True, True]
    assert res.safety_copy_mode == "sqlite_online_backup"
    assert res.schema_version == 22

    # Safety copy captured the post-backup WAL write (2 games, 5400s playtime)
    s_manifest = backup.verify_standalone_backup(res.safety_backup, manifest_path=res.safety_manifest)
    assert s_manifest["table_counts"]["games"] == 2
    assert s_manifest["playtime_seconds_sum"] == 5400.0

    # Restored target matches original v22 backup (1 game, 3600s playtime, user_version=22)
    restored_m = backup.verify_standalone_backup(db_path, expected_version=22)
    assert restored_m["table_counts"]["games"] == 1
    assert restored_m["playtime_seconds_sum"] == 3600.0

    # Sentinel blocks automatic re-migration until acknowledged
    with pytest.raises(backup.MigrationRecoveryPendingError):
        backup.check_recovery_blocks_migration(db_path.parent)
    ack = backup.acknowledge_recovery_state(db_path.parent, target_path=db_path, clock=clock)
    assert ack["state"] == "acknowledged" and ack["acknowledged"] is True
    backup.check_recovery_blocks_migration(db_path.parent)


def test_r2_corrupt_target_forensic_fallback(tmp_path: Path, clock) -> None:
    """R2: Corrupt target fails closed by default; forensic raw copy requires explicit opt-in."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    db_path.write_bytes(b"CORRUPT_HEADER_DATA_1234567890")
    Path(f"{db_path}-wal").write_bytes(b"WAL_FORENSIC_BYTES")
    Path(f"{db_path}-shm").write_bytes(b"SHM_FORENSIC_BYTES")

    # Default flag False -> fails closed, target untouched
    with pytest.raises(backup.BackupError, match="allow_corrupt_target_forensic_copy=True"):
        backup.restore_migration_backup(
            bres.backup_path, db_path, expected_version=22, manifest_path=bres.manifest_path, clock=clock
        )
    assert db_path.read_bytes() == b"CORRUPT_HEADER_DATA_1234567890"

    # Explicit opt-in True -> preserves .db + -wal + -shm byte-for-byte with SHA-256 manifest
    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        allow_corrupt_target_forensic_copy=True,
        clock=clock,
    )
    assert res.safety_copy_mode == "raw_forensic_copy"
    assert res.safety_backup.is_dir()
    fmeta = json.loads(res.safety_manifest.read_text(encoding="utf-8"))
    assert fmeta["sqlite_integrity_verified"] is False
    assert set(fmeta["files"].keys()) == {"db", "wal", "shm"}
    assert (res.safety_backup / "tracker.db").read_bytes() == b"CORRUPT_HEADER_DATA_1234567890"
    assert backup.verify_standalone_backup(db_path, expected_version=22)["table_counts"]["games"] == 1


def test_r3_fails_at_step2_invalid_backup_leaves_target_untouched(tmp_path: Path, clock) -> None:
    """R3: Corrupt or wrong-version backup aborts at Step 2 before creating any safety copy."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    before_bytes = db_path.read_bytes()
    sdir = tmp_path / "safety"

    bad_backup = tmp_path / "bad.db"
    bad_backup.write_bytes(b"not sqlite")
    with pytest.raises(backup.BackupError):
        backup.restore_migration_backup(bad_backup, db_path, safety_dir=sdir, clock=clock)
    assert not sdir.exists()
    assert db_path.read_bytes() == before_bytes

    # Wrong expected version
    with pytest.raises(backup.BackupError, match="schema version mismatch"):
        backup.restore_migration_backup(
            bres.backup_path, db_path, expected_version=21, safety_dir=sdir, clock=clock
        )
    assert not sdir.exists()
    assert backup.read_recovery_state(db_path.parent) is None


def test_r4_fails_at_step3_safety_copy_error_leaves_target_untouched(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4: Fault in Step 3 safety copy leaves target & sidecars completely untouched and writes no sentinel."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    _create_uncheckpointed_wal_files_then_detach(db_path, clock)
    before_bytes = db_path.read_bytes()

    def boom(*args, **kwargs):
        raise OSError("disk full during safety copy")

    monkeypatch.setattr(backup, "_create_safety_copy_online", boom)

    with pytest.raises(OSError, match="disk full"):
        backup.restore_migration_backup(
            bres.backup_path, db_path, expected_version=22, manifest_path=bres.manifest_path, clock=clock
        )
    assert db_path.read_bytes() == before_bytes
    assert Path(f"{db_path}-wal").exists()
    assert backup.read_recovery_state(db_path.parent) is None


def test_r5_fails_at_step4_staged_restore_error_preserves_safety_and_target(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5: Fault in Step 4 leaves verified safety copy intact and target completely untouched."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    before_bytes = db_path.read_bytes()
    sdir = tmp_path / "safety"

    def bad_stage(*args, **kwargs):
        raise backup.BackupError("injected staged restore parity mismatch")

    monkeypatch.setattr(backup, "_stage_verified_restore", bad_stage)

    with pytest.raises(backup.BackupError, match="staged restore parity mismatch"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )
    assert db_path.read_bytes() == before_bytes
    assert list(sdir.glob("pre_recovery_safety_*.db"))
    assert backup.read_recovery_state(db_path.parent) is None


def test_r6_fails_at_step6a_sharing_violation_and_step6bi_wal_locked(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6: Sharing violation before WAL deletion sets recovery_aborted_target_untouched and retries cleanly."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    _create_uncheckpointed_wal_files_then_detach(db_path, clock)
    before_bytes = db_path.read_bytes()
    sdir = tmp_path / "safety"

    def locked_target(path: Path) -> None:
        raise PermissionError("ERROR_SHARING_VIOLATION (32)")

    monkeypatch.setattr(backup, "_windows_check_exclusive_handle", locked_target)
    with pytest.raises(backup.BackupError, match="target and sidecars untouched"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )

    state = backup.read_recovery_state(db_path.parent)
    assert state is not None
    assert state["state"] == "recovery_aborted_target_untouched"
    assert state["destructive_phase_entered"] is False
    assert db_path.read_bytes() == before_bytes
    assert Path(f"{db_path}-wal").exists() and Path(f"{db_path}-shm").exists()

    # Clear fault and retry -> reuses verified safety copy cleanly
    monkeypatch.setattr(backup, "_windows_check_exclusive_handle", lambda p: None)
    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        safety_dir=sdir,
        clock=clock,
    )
    assert res.reused_existing_artifacts is True
    assert res.schema_version == 22


def test_r7_fails_at_step6c_swap_error_resumes_from_authoritative_artifacts(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R7: Swap failure after sidecar removal keeps recovery_in_progress and reuses original artifacts on retry."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    _create_uncheckpointed_wal_files_then_detach(db_path, clock)
    sdir = tmp_path / "safety"

    orig_replace = backup._replace_target_file

    def fail_swap(staged: Path, target: Path) -> None:
        raise OSError("injected MoveFileExW failure")

    monkeypatch.setattr(backup, "_replace_target_file", fail_swap)
    with pytest.raises(backup.BackupError, match="target replacement failed"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )

    state = backup.read_recovery_state(db_path.parent)
    assert state is not None and state["state"] == "recovery_in_progress"
    assert state["destructive_phase_entered"] is True
    orig_safety = Path(state["safety_backup"])
    orig_safety_sha = backup._sha256_file(orig_safety)

    # Startup check blocks auto-migration
    with pytest.raises(backup.MigrationRecoveryPendingError):
        backup.check_recovery_blocks_migration(db_path.parent)

    # Clear fault & retry -> must NOT create a new safety copy from incomplete target
    monkeypatch.setattr(backup, "_replace_target_file", orig_replace)
    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        safety_dir=sdir,
        clock=clock,
    )
    assert res.reused_existing_artifacts is True
    assert res.safety_backup == orig_safety
    assert backup._sha256_file(orig_safety) == orig_safety_sha
    assert len(list(sdir.glob("pre_recovery_safety_*.db"))) == 1


def test_r8_fails_at_step7_post_swap_verify_preserves_diagnostic_on_retry(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8: Post-swap verification failure sets recovery_failed_post_verify; retry preserves diagnostic & recovers."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    sdir = tmp_path / "safety"

    orig_verify = backup._post_swap_verify

    def fail_post(*args, **kwargs):
        raise backup.BackupError("injected post-swap checksum error")

    monkeypatch.setattr(backup, "_post_swap_verify", fail_post)
    with pytest.raises(backup.BackupError, match="post-swap verification failed"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )

    state = backup.read_recovery_state(db_path.parent)
    assert state is not None and state["state"] == "recovery_failed_post_verify"
    orig_safety = Path(state["safety_backup"])
    orig_safety_sha = backup._sha256_file(orig_safety)

    with pytest.raises(backup.MigrationRecoveryPendingError):
        backup.check_recovery_blocks_migration(db_path.parent)

    # Clear fault & retry -> diagnostic copy saved separately, safety_backup untouched, restore succeeds
    monkeypatch.setattr(backup, "_post_swap_verify", orig_verify)
    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        safety_dir=sdir,
        clock=clock,
    )
    assert res.reused_existing_artifacts is True
    assert res.safety_backup == orig_safety
    assert backup._sha256_file(orig_safety) == orig_safety_sha
    assert list(sdir.glob("failed_post_verify_*.db"))
    assert backup.read_recovery_state(db_path.parent)["state"] == "recovered_pending_acknowledgment"


def test_r9_interrupted_in_progress_already_completed_swap_and_manual_intervention(
    tmp_path: Path, clock
) -> None:
    """R9: Detects already-completed swap on crash before Step 8; fails closed on corrupt artifact/mismatch."""
    import shutil

    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    sdir = tmp_path / "safety"
    safety_path, safety_manifest, _ = backup._create_safety_copy_online(db_path, sdir, clock=clock)
    other_backup = backup.create_verified_migration_backup(
        db_path, tmp_path / "backups2", target_version=23, clock=clock
    )

    # Simulate crash right AFTER Step 6c swap completed: sidecars deleted, target replaced by standalone v22 backup
    Path(f"{db_path}-wal").unlink(missing_ok=True)
    Path(f"{db_path}-shm").unlink(missing_ok=True)
    shutil.copy2(bres.backup_path, db_path)

    backup.write_recovery_state_atomic(
        db_path.parent,
        {
            "state": "recovery_in_progress",
            "destructive_phase_entered": True,
            "recovered_to_version": 22,
            "blocked_target_version": 23,
            "backup_source": str(bres.backup_path),
            "backup_manifest": str(bres.manifest_path),
            "safety_backup": str(safety_path),
            "safety_manifest": str(safety_manifest),
            "safety_copy_mode": "sqlite_online_backup",
            "staged_path": str(db_path.parent / ".restore-already-moved.restore-tmp"),
            "started_at": to_iso(clock()),
            "acknowledged": False,
        },
    )

    # Unrequested backup substitution MUST fail closed
    with pytest.raises(backup.MigrationRecoveryManualInterventionError, match="substitution"):
        backup.restore_migration_backup(
            other_backup.backup_path, db_path, expected_version=22, safety_dir=sdir, clock=clock
        )

    # Tampering with safety_backup MUST fail closed (zero filename-only trust!)
    orig_safety_bytes = safety_path.read_bytes()
    safety_path.write_bytes(b"TAMPERED_SAFETY_COPY")
    with pytest.raises(backup.MigrationRecoveryManualInterventionError, match="independent verification"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )
    safety_path.write_bytes(orig_safety_bytes)

    # Resuming with valid verified artifacts finalizes cleanly without re-swapping
    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        safety_dir=sdir,
        clock=clock,
    )
    assert res.already_completed is True
    assert res.reused_existing_artifacts is True
    assert backup.read_recovery_state(db_path.parent)["state"] == "recovered_pending_acknowledgment"


def test_r10_concurrent_recovery_lock_and_safety_filename_collision(
    tmp_path: Path, clock
) -> None:
    """R10: Concurrent recovery blocked cleanly by MigrationLock; colliding safety filename gets -1 suffix."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    sdir = tmp_path / "safety"
    sdir.mkdir()
    # Pre-seed colliding safety filename for the exact frozen clock timestamp
    colliding = sdir / "pre_recovery_safety_20260101T120000000Z.db"
    colliding.write_bytes(b"EXISTING_SAFETY_FILE_DO_NOT_OVERWRITE")

    # Hold exclusive migration lock in child process -> concurrent recovery fails cleanly on lock
    holder_code = (
        "import sys, time; from achievement_tracker.migration_lock import MigrationLock; "
        "l = MigrationLock(sys.argv[1]); l.acquire(); print('HELD', flush=True); time.sleep(60)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(db_path.parent)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "HELD"
        with pytest.raises(MigrationLockError):
            backup.restore_migration_backup(
                bres.backup_path,
                db_path,
                expected_version=22,
                manifest_path=bres.manifest_path,
                safety_dir=sdir,
                lock_timeout_seconds=0.15,
                clock=clock,
            )
    finally:
        proc.kill()
        proc.wait(timeout=5)

    # Now lock is free -> recovery succeeds with -1 safety filename and zero overwrite of colliding file
    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        safety_dir=sdir,
        clock=clock,
    )
    assert colliding.read_bytes() == b"EXISTING_SAFETY_FILE_DO_NOT_OVERWRITE"
    assert res.safety_backup.name == "pre_recovery_safety_20260101T120000000Z-1.db"


def test_r11_partial_wal_deleted_shm_fails_restart_reuses_verified_artifacts(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R11: -wal deletion succeeds, -shm deletion fails; restart verifies & reuses original artifacts without re-copying incomplete target."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    _create_uncheckpointed_wal_files_then_detach(db_path, clock)
    sdir = tmp_path / "safety"
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    assert wal_path.is_file() and shm_path.is_file()

    orig_unlink = backup._unlink_sidecar
    orig_backup_sha = backup._sha256_file(bres.backup_path)

    def fail_only_on_shm(sidecar: Path) -> bool:
        if sidecar.name.endswith("-shm"):
            raise PermissionError("ERROR_SHARING_VIOLATION on -shm after -wal deleted")
        return orig_unlink(sidecar)

    monkeypatch.setattr(backup, "_unlink_sidecar", fail_only_on_shm)

    with pytest.raises(backup.BackupError, match="partial sidecar deletion"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )

    # Confirm exact partial-deletion state: -wal GONE, -shm STILL PRESENT, sentinel recovery_in_progress
    assert not wal_path.exists()
    assert shm_path.exists()
    state = backup.read_recovery_state(db_path.parent)
    assert state is not None
    assert state["state"] == "recovery_in_progress"
    assert state["destructive_phase_entered"] is True
    orig_safety = Path(state["safety_backup"])
    orig_safety_sha = backup._sha256_file(orig_safety)

    # Simulated restart: startup migration check MUST block automatic v23 migration
    with pytest.raises(backup.MigrationRecoveryPendingError):
        backup.check_recovery_blocks_migration(db_path.parent)

    # Clear -shm fault AND assert _create_safety_copy_online is NEVER called on retry!
    monkeypatch.setattr(backup, "_unlink_sidecar", orig_unlink)
    monkeypatch.setattr(
        backup,
        "_create_safety_copy_online",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("MUST NOT create a new safety copy from incomplete target_path!")
        ),
    )

    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        safety_dir=sdir,
        clock=clock,
    )
    assert res.reused_existing_artifacts is True
    assert res.safety_backup == orig_safety
    assert backup._sha256_file(orig_safety) == orig_safety_sha
    assert backup._sha256_file(bres.backup_path) == orig_backup_sha
    assert len(list(sdir.glob("pre_recovery_safety_*.db"))) == 1
    assert not wal_path.exists() and not shm_path.exists()

    # Restored target verified read-only at exact user_version == 22 + manifest parity
    verified = backup.verify_standalone_backup(db_path, expected_version=22)
    assert verified["user_version"] == 22
    assert verified["table_counts"] == bres.manifest["table_counts"]
    assert verified["playtime_seconds_sum"] == bres.manifest["playtime_seconds_sum"]

    # Automatic v23 migration stays blocked until explicit acknowledgment
    assert backup.read_recovery_state(db_path.parent)["state"] == "recovered_pending_acknowledgment"
    assert backup.read_recovery_state(db_path.parent)["acknowledged"] is False
    with pytest.raises(backup.MigrationRecoveryPendingError):
        backup.check_recovery_blocks_migration(db_path.parent)

    ack = backup.acknowledge_recovery_state(db_path.parent, target_path=db_path, clock=clock)
    assert ack["state"] == "acknowledged" and ack["acknowledged"] is True
    backup.check_recovery_blocks_migration(db_path.parent)


@pytest.mark.parametrize(
    "bad_sentinel",
    [
        {"state": "unexpected_corrupt_state", "acknowledged": False},
        {"state": "", "acknowledged": False},
        {"state": None, "acknowledged": False},
        {"acknowledged": False},
        {"state": "acknowledged", "acknowledged": False},
    ],
)
def test_unknown_or_malformed_recovery_sentinel_state_fails_closed(
    tmp_path: Path, clock, bad_sentinel: dict[str, object]
) -> None:
    """Finding 2: Unknown/malformed sentinel state must fail closed without touching sentinel or target."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    _create_uncheckpointed_wal_files_then_detach(db_path, clock)
    sdir = tmp_path / "safety"
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")

    before_db = db_path.read_bytes()
    before_wal = wal_path.read_bytes()
    before_shm = shm_path.read_bytes()
    rpath = backup.write_recovery_state_atomic(db_path.parent, bad_sentinel)
    before_sentinel = rpath.read_bytes()

    with pytest.raises(
        backup.MigrationRecoveryManualInterventionError,
        match="unknown, malformed, or unsupported state",
    ):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )

    assert rpath.read_bytes() == before_sentinel
    assert db_path.read_bytes() == before_db
    assert wal_path.read_bytes() == before_wal
    assert shm_path.read_bytes() == before_shm
    assert not sdir.exists()


def test_recovery_aborted_does_not_reuse_stale_safety_copy_when_playtime_changes(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: In-place playtime UPDATE (same row counts) invalidates stale safety-copy reuse."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    sdir = tmp_path / "safety"

    # Trigger Step 6a abort so sentinel transitions to recovery_aborted_target_untouched
    monkeypatch.setattr(
        backup,
        "_windows_check_exclusive_handle",
        lambda p: (_ for _ in ()).throw(PermissionError("ERROR_SHARING_VIOLATION (32)")),
    )
    with pytest.raises(backup.BackupError, match="target and sidecars untouched"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )

    state = backup.read_recovery_state(db_path.parent)
    assert state is not None and state["state"] == "recovery_aborted_target_untouched"
    orig_safety = Path(state["safety_backup"])
    orig_safety_manifest = Path(state["safety_manifest"])
    orig_safety_sha = backup._sha256_file(orig_safety)
    orig_meta = backup.verify_standalone_backup(orig_safety, manifest_path=orig_safety_manifest)
    assert orig_meta["playtime_seconds_sum"] == 3600.0

    # Mutate playtime_seconds IN PLACE while preserving identical row counts across all tables
    conn = open_database(db_path)
    try:
        conn.execute("UPDATE game_platform_playtime SET playtime_seconds = 7200.0")
    finally:
        conn.close()

    # Clear lock fault and retry -> MUST NOT reuse stale safety copy
    monkeypatch.setattr(backup, "_windows_check_exclusive_handle", lambda p: None)
    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        safety_dir=sdir,
        clock=clock,
    )
    assert res.reused_existing_artifacts is False
    assert res.safety_backup != orig_safety
    assert backup._sha256_file(orig_safety) == orig_safety_sha
    assert len(list(sdir.glob("pre_recovery_safety_*.db"))) == 2

    new_safety_meta = backup.verify_standalone_backup(
        res.safety_backup, manifest_path=res.safety_manifest
    )
    assert new_safety_meta["table_counts"] == orig_meta["table_counts"]
    assert new_safety_meta["playtime_seconds_sum"] == 7200.0

    # Restored target matches the verified v22 backup
    restored = backup.verify_standalone_backup(db_path, expected_version=22)
    assert restored["playtime_seconds_sum"] == 3600.0


def test_r8_failed_post_verify_rejects_unrequested_backup_substitution_and_allows_override(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 4a: recovery_failed_post_verify rejects silent backup substitution unless override_backup_source=True."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    # Create a second valid v22 backup with distinct content
    alt_db = tmp_path / "alt" / "tracker.db"
    conn = open_database(alt_db)
    try:
        gid = add_game(conn, "Alternate Backup Game", clock=clock)
        conn.execute(
            "INSERT INTO game_platform_playtime (game_id, platform, playtime_seconds, synced_at) "
            "VALUES (?, 'steam', 900.0, ?)",
            (gid, to_iso(clock())),
        )
    finally:
        conn.close()
    other_backup = backup.create_verified_migration_backup(
        alt_db, tmp_path / "backups_alt", target_version=23, clock=clock
    )
    sdir = tmp_path / "safety"

    orig_verify = backup._post_swap_verify
    monkeypatch.setattr(
        backup,
        "_post_swap_verify",
        lambda *a, **k: (_ for _ in ()).throw(backup.BackupError("injected post-verify error")),
    )
    with pytest.raises(backup.BackupError, match="post-swap verification failed"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )

    rpath = backup.recovery_state_path(db_path.parent)
    before_sentinel = rpath.read_bytes()
    monkeypatch.setattr(backup, "_post_swap_verify", orig_verify)

    # Unrequested backup substitution MUST fail closed without modifying sentinel or target
    with pytest.raises(backup.MigrationRecoveryManualInterventionError, match="substitution"):
        backup.restore_migration_backup(
            other_backup.backup_path,
            db_path,
            expected_version=22,
            manifest_path=other_backup.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )
    assert rpath.read_bytes() == before_sentinel
    assert not list(sdir.glob("failed_post_verify_*.db"))

    # Explicit override_backup_source=True succeeds and records override_history
    res = backup.restore_migration_backup(
        other_backup.backup_path,
        db_path,
        expected_version=22,
        manifest_path=other_backup.manifest_path,
        safety_dir=sdir,
        override_backup_source=True,
        clock=clock,
    )
    assert res.backup_source == other_backup.backup_path.resolve()
    assert res.schema_version == 22
    final_state = backup.read_recovery_state(db_path.parent)
    assert final_state is not None
    assert final_state["state"] == "recovered_pending_acknowledgment"
    assert final_state["backup_source"] == str(other_backup.backup_path.resolve())
    assert len(final_state["override_history"]) == 1
    assert backup.verify_standalone_backup(db_path, expected_version=22)["playtime_seconds_sum"] == 900.0


def test_r6_step6bi_wal_unlink_permission_error_leaves_target_untouched_and_retries(
    tmp_path: Path, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 4b: Distinct Step 6b-i fault (-wal unlink PermissionError before removal) aborts safely and retries."""
    db_path, bres = _create_v22_with_backup(tmp_path, clock)
    _create_uncheckpointed_wal_files_then_detach(db_path, clock)
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    assert wal_path.is_file() and shm_path.is_file()

    before_db = db_path.read_bytes()
    before_wal = wal_path.read_bytes()
    sdir = tmp_path / "safety"

    orig_unlink = backup._unlink_sidecar

    def fail_on_wal_before_removal(sidecar: Path) -> bool:
        if sidecar.name.endswith("-wal"):
            raise PermissionError("ERROR_SHARING_VIOLATION on -wal before removal")
        return orig_unlink(sidecar)

    monkeypatch.setattr(backup, "_windows_check_exclusive_handle", lambda p: None)
    monkeypatch.setattr(backup, "_unlink_sidecar", fail_on_wal_before_removal)

    with pytest.raises(backup.BackupError, match="before deleting WAL sidecar"):
        backup.restore_migration_backup(
            bres.backup_path,
            db_path,
            expected_version=22,
            manifest_path=bres.manifest_path,
            safety_dir=sdir,
            clock=clock,
        )

    # Target DB and both sidecars MUST remain intact and unremoved
    assert db_path.read_bytes() == before_db
    assert wal_path.is_file() and wal_path.read_bytes() == before_wal
    assert shm_path.is_file()
    # Verify target DB contents remain intact and readable
    live_conn = sqlite3.connect(backup._sqlite_ro_uri(db_path), uri=True, timeout=5.0)
    try:
        assert live_conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 2
        assert live_conn.execute("SELECT SUM(playtime_seconds) FROM game_platform_playtime").fetchone()[0] == 5400.0
    finally:
        live_conn.close()

    # Sentinel accurately records safe pre-destructive abort
    state = backup.read_recovery_state(db_path.parent)
    assert state is not None
    assert state["state"] == "recovery_aborted_target_untouched"
    assert state["destructive_phase_entered"] is False
    assert state["staged_path"] is None
    assert "ERROR_SHARING_VIOLATION on -wal before removal" in str(state.get("abort_error"))

    # Clearing fault and retrying reuses verified safety copy cleanly and completes v22 restore
    monkeypatch.setattr(backup, "_unlink_sidecar", orig_unlink)
    res = backup.restore_migration_backup(
        bres.backup_path,
        db_path,
        expected_version=22,
        manifest_path=bres.manifest_path,
        safety_dir=sdir,
        clock=clock,
    )
    assert res.reused_existing_artifacts is True
    assert res.schema_version == 22
    assert not wal_path.exists() and not shm_path.exists()
    assert backup.read_recovery_state(db_path.parent)["state"] == "recovered_pending_acknowledgment"
    restored = backup.verify_standalone_backup(db_path, expected_version=22)
    assert restored["table_counts"] == bres.manifest["table_counts"]
    assert restored["playtime_seconds_sum"] == bres.manifest["playtime_seconds_sum"]
