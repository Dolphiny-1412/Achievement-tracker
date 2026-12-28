"""Phase 1 tests for OS-kernel exclusive MigrationLock (contention & crash release)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from achievement_tracker.migration_lock import MigrationLock, MigrationLockError


_HOLDER_SCRIPT = """
import sys, time
from achievement_tracker.migration_lock import MigrationLock

db_dir = sys.argv[1]
mode = sys.argv[2]
lock = MigrationLock(db_dir, timeout_seconds=1.0)
lock.acquire()
print("LOCK_ACQUIRED", flush=True)
if mode == "hold_until_killed":
    time.sleep(60)
elif mode == "hold_then_release":
    time.sleep(0.3)
    lock.release()
    print("LOCK_RELEASED", flush=True)
"""


def _spawn_holder(db_dir: Path, mode: str) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER_SCRIPT, str(db_dir), mode],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    assert line == "LOCK_ACQUIRED", f"child failed: {proc.stderr.read() if proc.stderr else ''}"
    return proc


def test_migration_lock_acquire_release_and_reacquire(tmp_path: Path) -> None:
    lock = MigrationLock(tmp_path, timeout_seconds=0.5)
    assert not lock.is_acquired
    with lock:
        assert lock.is_acquired
        assert lock.lock_path.exists()
    assert not lock.is_acquired

    # Re-acquiring after clean release succeeds even though .migration.lock file still exists
    with MigrationLock(tmp_path, timeout_seconds=0.5) as lock2:
        assert lock2.is_acquired


def test_migration_lock_blocks_contending_process_until_timeout(tmp_path: Path) -> None:
    holder = _spawn_holder(tmp_path, "hold_until_killed")
    try:
        contender = MigrationLock(tmp_path, timeout_seconds=0.25, poll_interval=0.03)
        with pytest.raises(MigrationLockError, match="could not acquire exclusive migration lock"):
            contender.acquire()
    finally:
        holder.kill()
        holder.wait(timeout=5)


def test_migration_lock_auto_releases_on_abrupt_process_crash(tmp_path: Path) -> None:
    """Killing the holder abruptly (proc.kill / TerminateProcess) immediately frees the kernel lock."""
    holder = _spawn_holder(tmp_path, "hold_until_killed")
    # Confirm lock is actively held before crash
    with pytest.raises(MigrationLockError):
        MigrationLock(tmp_path, timeout_seconds=0.1, poll_interval=0.02).acquire()

    # Abruptly terminate the holder process (no finally / no release() executed!)
    holder.kill()
    holder.wait(timeout=5)

    # Even though .migration.lock file still exists on disk, kernel lock is immediately free
    assert (tmp_path / ".migration.lock").exists()
    with MigrationLock(tmp_path, timeout_seconds=1.0) as recovered:
        assert recovered.is_acquired


def test_migration_lock_acquires_after_holder_releases(tmp_path: Path) -> None:
    holder = _spawn_holder(tmp_path, "hold_then_release")
    try:
        with MigrationLock(tmp_path, timeout_seconds=3.0, poll_interval=0.05) as waiter:
            assert waiter.is_acquired
    finally:
        holder.wait(timeout=5)


def test_migration_lock_fails_closed_when_parent_is_not_directory(tmp_path: Path) -> None:
    not_a_dir = tmp_path / "blocker_file"
    not_a_dir.write_text("x", encoding="utf-8")
    with pytest.raises(MigrationLockError):
        MigrationLock(not_a_dir, timeout_seconds=0.1).acquire()
