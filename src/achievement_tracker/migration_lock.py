"""OS-kernel exclusive migration lockfile.

Uses OS kernel file locks rather than PID-file existence checks so that if a
process crashes abruptly (power loss, ``TerminateProcess``, ``SIGKILL``), the
operating system kernel immediately releases the lock without leaving a stale
deadlock behind.

* **Windows:** Win32 ``CreateFileW`` with share-mode ``0`` (exclusive handle;
  no other process can open the file for read, write, or delete while held).
* **POSIX:** ``fcntl.flock(fd, LOCK_EX | LOCK_NB)``.
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path
from types import TracebackType

DEFAULT_LOCK_FILENAME = ".migration.lock"

# Win32 constants
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_SHARE_NONE = 0x00000000
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ERROR_SHARING_VIOLATION = 32
_ERROR_LOCK_VIOLATION = 33
_ERROR_ACCESS_DENIED = 5


class MigrationLockError(RuntimeError):
    """Could not acquire or manage the exclusive migration lock."""


class MigrationLock:
    """Exclusive OS-kernel lock guarding migration and recovery operations."""

    def __init__(
        self,
        db_dir: str | Path,
        *,
        timeout_seconds: float = 10.0,
        poll_interval: float = 0.05,
        lock_filename: str = DEFAULT_LOCK_FILENAME,
    ) -> None:
        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must be >= 0")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be > 0")
        self._db_dir = Path(db_dir).resolve()
        self._lock_path = self._db_dir / lock_filename
        self._timeout_seconds = float(timeout_seconds)
        self._poll_interval = float(poll_interval)
        self._win_handle: int | None = None
        self._posix_fd: int | None = None
        self._kernel32 = None

        if sys.platform == "win32":
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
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
            self._kernel32 = k32

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def is_acquired(self) -> bool:
        return self._win_handle is not None or self._posix_fd is not None

    def acquire(self, *, timeout_seconds: float | None = None) -> MigrationLock:
        """Acquire the exclusive OS kernel lock, polling up to ``timeout_seconds``."""
        if self.is_acquired:
            return self
        timeout = self._timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        if timeout < 0:
            raise ValueError("timeout_seconds must be >= 0")

        try:
            self._db_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise MigrationLockError(
                f"could not create lock directory {self._db_dir}: {exc}"
            ) from exc

        if sys.platform == "win32":
            self._acquire_windows(timeout)
        else:
            self._acquire_posix(timeout)
        return self

    def _acquire_windows(self, timeout: float) -> None:
        assert self._kernel32 is not None
        deadline = time.monotonic() + timeout
        target = str(self._lock_path)
        while True:
            handle = self._kernel32.CreateFileW(
                target,
                _GENERIC_READ | _GENERIC_WRITE,
                _SHARE_NONE,
                None,
                _OPEN_ALWAYS,
                _FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if handle is not None and int(handle) != _INVALID_HANDLE_VALUE:
                self._win_handle = int(handle)
                return

            err = ctypes.get_last_error()
            if err in (_ERROR_SHARING_VIOLATION, _ERROR_LOCK_VIOLATION):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MigrationLockError(
                        f"could not acquire exclusive migration lock {self._lock_path} "
                        f"within {timeout:.2f}s (another process holds the lock; Win32 error {err})"
                    )
                time.sleep(min(self._poll_interval, remaining))
                continue

            if err == _ERROR_ACCESS_DENIED:
                raise MigrationLockError(
                    f"permission denied acquiring migration lock {self._lock_path} "
                    f"(directory or file may be read-only; Win32 error {err})"
                )

            raise MigrationLockError(
                f"failed to acquire migration lock {self._lock_path} (Win32 error {err})"
            )

    def _acquire_posix(self, timeout: float) -> None:
        import fcntl

        deadline = time.monotonic() + timeout
        try:
            fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise MigrationLockError(
                f"could not open migration lock {self._lock_path}: {exc}"
            ) from exc

        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._posix_fd = fd
                    return
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MigrationLockError(
                            f"could not acquire exclusive migration lock {self._lock_path} "
                            f"within {timeout:.2f}s (another process holds the lock)"
                        ) from None
                    time.sleep(min(self._poll_interval, remaining))
        except BaseException:
            os.close(fd)
            raise

    def release(self) -> None:
        """Release the OS kernel lock idempotently."""
        if self._win_handle is not None:
            handle = self._win_handle
            self._win_handle = None
            assert self._kernel32 is not None
            self._kernel32.CloseHandle(handle)
        if self._posix_fd is not None:
            import fcntl

            fd = self._posix_fd
            self._posix_fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def __enter__(self) -> MigrationLock:
        return self.acquire()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
