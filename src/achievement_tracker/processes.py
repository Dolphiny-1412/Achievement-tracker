"""Process listing: the OS abstraction layer for game detection.

Everything above this module talks to a :class:`ProcessProvider`, never to
psutil or the OS directly. That keeps the session logic testable with
:class:`FakeProcessProvider` and lets a stricter provider be swapped in later
(for example a snapshot-only provider for anti-cheat titles).

Safety: providers only *list* processes. They never read process memory,
inject code, or write to another process.
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from typing import Iterable, Protocol

# Built-in anti-cheat process blocklist (strictly process-list-only detection).
# Processes matching these exact names or substrings NEVER get per-PID path
# queries or handles — they are read solely from the global OS process list.
ANTICHEAT_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        # Riot Vanguard / VALORANT / League
        "vgtray.exe",
        "vgc.exe",
        "valorant.exe",
        "valorant-win64-shipping.exe",
        "riotclientservices.exe",
        "riotclientux.exe",
        "leagueclient.exe",
        "league of legends.exe",
        # Easy Anti-Cheat / BattlEye / Fortnite / Apex / FACEIT / GameGuard
        "easyanticheat.exe",
        "easyanticheat_eos.exe",
        "beservice.exe",
        "bedaisy.exe",
        "fortniteclient-win64-shipping.exe",
        "fortnitebootstrapper.exe",
        "fortnitelauncher.exe",
        "r5apex.exe",
        "faceitclient.exe",
        "eseaclient.exe",
        "gamemon.des",
        "gamemon64.des",
    }
)

ANTICHEAT_NAME_SUBSTRINGS: tuple[str, ...] = (
    "easyanticheat",
    "battleye",
    "vanguard",
    "valorant",
    "anticheat",
)


def is_anticheat_process(name: str) -> bool:
    """Return True if ``name`` belongs to a known anti-cheat service or protected game."""
    low = name.strip().lower()
    if not low:
        return False
    if low in ANTICHEAT_PROCESS_NAMES:
        return True
    return any(sub in low for sub in ANTICHEAT_NAME_SUBSTRINGS)


@dataclass(frozen=True)
class ProcessInfo:
    """One running process as seen at a single point in time.

    ``exe_path`` is None when the OS refuses to reveal it (protected or
    elevated processes). ``create_time`` is seconds since the epoch; together
    with ``pid`` it identifies a process uniquely, because Windows recycles
    pids quickly.
    """

    pid: int
    name: str
    exe_path: str | None
    create_time: float

    @property
    def identity(self) -> tuple[int, float]:
        return (self.pid, self.create_time)


class ProviderError(RuntimeError):
    """The process list could not be read at all (not a per-process denial)."""


class ProcessProvider(Protocol):
    def list_processes(self) -> list[ProcessInfo]:
        """Return a snapshot of running processes or raise ProviderError."""
        ...


class FakeProcessProvider:
    """In-memory provider for tests: set ``processes`` or ``fail`` directly."""

    def __init__(self, processes: Iterable[ProcessInfo] = ()) -> None:
        self.processes: list[ProcessInfo] = list(processes)
        self.fail: bool = False

    def list_processes(self) -> list[ProcessInfo]:
        if self.fail:
            raise ProviderError("simulated provider failure")
        return list(self.processes)


class PsutilProcessProvider:
    """Real provider backed by psutil (install the ``monitor`` extra).

    Uses ``process_iter`` with an attribute list: psutil then fills denied
    attributes with None instead of raising, and silently skips processes
    that exit mid-iteration.
    """

    _ATTRS = ["pid", "name", "exe", "create_time"]

    def __init__(self) -> None:
        try:
            import psutil  # noqa: F401  (imported lazily: optional dependency)
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise ProviderError(
                "psutil is not installed; install with: pip install -e \".[monitor]\""
            ) from exc
        self._psutil = psutil

    def list_processes(self) -> list[ProcessInfo]:
        try:
            result: list[ProcessInfo] = []
            for proc in self._psutil.process_iter(self._ATTRS, ad_value=None):
                info = proc.info
                name = info.get("name")
                create_time = info.get("create_time")
                if not name or create_time is None:
                    # Without a name there is nothing to match; without a
                    # create time the process cannot be identified safely.
                    continue
                result.append(
                    ProcessInfo(
                        pid=int(info["pid"]),
                        name=str(name),
                        exe_path=info.get("exe") or None,
                        create_time=float(create_time),
                    )
                )
            return result
        except Exception as exc:  # any failure means "no reliable snapshot"
            raise ProviderError(f"could not list processes: {exc}") from exc


# -- Zero-handle Windows snapshot provider (NtQuerySystemInformation) ---------

_INFO_CLASS_PROCESS = 5
_INFO_CLASS_PROCESS_ID = 88
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_WINDOWS_EPOCH_DIFF_SECONDS = 11644473600  # 1601-01-01 to 1970-01-01


if sys.platform == "win32":
    from ctypes import wintypes

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    class _SYSTEM_PROCESS_INFORMATION_PREFIX(ctypes.Structure):
        _fields_ = [
            ("NextEntryOffset", wintypes.ULONG),
            ("NumberOfThreads", wintypes.ULONG),
            ("WorkingSetPrivateSize", ctypes.c_int64),
            ("HardFaultCount", wintypes.ULONG),
            ("NumberOfThreadsHighWatermark", wintypes.ULONG),
            ("CycleTime", ctypes.c_uint64),
            ("CreateTime", ctypes.c_int64),
            ("UserTime", ctypes.c_int64),
            ("KernelTime", ctypes.c_int64),
            ("ImageName", _UNICODE_STRING),
            ("BasePriority", ctypes.c_long),
            ("UniqueProcessId", ctypes.c_void_p),
        ]

    class _SYSTEM_PROCESS_ID_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("ProcessId", ctypes.c_void_p),
            ("ImageName", _UNICODE_STRING),
        ]


def _nt_device_to_dos_path(path: str, device_map: dict[str, str]) -> str:
    low = path.lower()
    for dev, drive in sorted(device_map.items(), key=lambda kv: -len(kv[0])):
        if low.startswith(dev + "\\") or low == dev:
            return drive + path[len(dev) :]
    return path


class WindowsSnapshotProcessProvider:
    """Zero-handle Windows process provider backed by ``NtQuerySystemInformation``.

    Why not psutil on Windows:
    * ``psutil.Process.create_time()`` and ``exe()`` call ``OpenProcess`` on
      every process first (falling back to ``NtQuerySystemInformation`` only
      after ``AccessDenied``).
    * This provider NEVER calls ``OpenProcess`` on any process:
      1. Reads ``(pid, name, create_time)`` for all processes in one global
         ``NtQuerySystemInformation(SystemProcessInformation)`` snapshot.
      2. For non-anti-cheat processes only (when ``query_paths=True``), reads
         the image path via ``NtQuerySystemInformation(SystemProcessIdInformation)``
         and maps ``\\Device\\...`` to drive letters via ``QueryDosDeviceW`` —
         still with zero process handles.
      3. For any process matching :func:`is_anticheat_process`, skips per-PID
         queries completely and returns ``exe_path=None`` (name-only detection).
    """

    def __init__(self, *, query_paths: bool = True) -> None:
        if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise ProviderError("WindowsSnapshotProcessProvider requires 64-bit Windows")
        self._query_paths = query_paths
        self._ntdll = ctypes.WinDLL("ntdll")
        self._ntdll.NtQuerySystemInformation.argtypes = [
            ctypes.c_ulong,
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        self._ntdll.NtQuerySystemInformation.restype = ctypes.c_uint32
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._device_map: dict[str, str] = self._build_dos_device_map()

    def _build_dos_device_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        buf = ctypes.create_unicode_buffer(1024)
        for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            drive = f"{ch}:"
            if self._kernel32.QueryDosDeviceW(drive, buf, len(buf)):
                dev = buf.value
                if dev:
                    mapping[dev.lower()] = drive
        return mapping

    def _query_image_path_no_handle(self, pid: int) -> str | None:
        if pid <= 4:
            return None
        buf = ctypes.create_unicode_buffer(512)
        info = _SYSTEM_PROCESS_ID_INFORMATION()
        info.ProcessId = ctypes.c_void_p(pid)
        info.ImageName.Length = 0
        info.ImageName.MaximumLength = 512 * 2
        info.ImageName.Buffer = ctypes.addressof(buf)
        status = self._ntdll.NtQuerySystemInformation(
            _INFO_CLASS_PROCESS_ID, ctypes.byref(info), ctypes.sizeof(info), None
        )
        if status == _STATUS_INFO_LENGTH_MISMATCH and info.ImageName.MaximumLength > 0:
            nchars = (info.ImageName.MaximumLength // 2) + 1
            buf = ctypes.create_unicode_buffer(nchars)
            info.ImageName.Buffer = ctypes.addressof(buf)
            status = self._ntdll.NtQuerySystemInformation(
                _INFO_CLASS_PROCESS_ID, ctypes.byref(info), ctypes.sizeof(info), None
            )
        if status != 0 or info.ImageName.Length == 0:
            return None
        raw = ctypes.wstring_at(info.ImageName.Buffer, info.ImageName.Length // 2)
        dos = _nt_device_to_dos_path(raw, self._device_map)
        if dos == raw and raw.lower().startswith("\\device\\"):
            # Refresh once in case a removable drive was plugged in since startup
            self._device_map = self._build_dos_device_map()
            dos = _nt_device_to_dos_path(raw, self._device_map)
        return dos

    def _snapshot_entries(self) -> list[tuple[int, str, float]]:
        size = 1024 * 1024
        ret_len = ctypes.c_ulong(0)
        while True:
            buf = ctypes.create_string_buffer(size)
            status = self._ntdll.NtQuerySystemInformation(
                _INFO_CLASS_PROCESS, buf, size, ctypes.byref(ret_len)
            )
            if status == _STATUS_INFO_LENGTH_MISMATCH:
                size = max(size * 2, ret_len.value + 65536)
                continue
            if status != 0:
                raise ProviderError(f"NtQuerySystemInformation failed (status=0x{status:08x})")
            break

        base = ctypes.addressof(buf)
        offset = 0
        entries: list[tuple[int, str, float]] = []
        while True:
            entry = _SYSTEM_PROCESS_INFORMATION_PREFIX.from_address(base + offset)
            pid = int(entry.UniqueProcessId or 0)
            if entry.ImageName.Length and entry.ImageName.Buffer:
                name = ctypes.wstring_at(entry.ImageName.Buffer, entry.ImageName.Length // 2)
            else:
                name = ""
            ct = (
                (entry.CreateTime / 10_000_000.0) - _WINDOWS_EPOCH_DIFF_SECONDS
                if entry.CreateTime > 0
                else 0.0
            )
            if name and ct > 0.0:
                entries.append((pid, name, ct))
            if entry.NextEntryOffset == 0:
                break
            offset += entry.NextEntryOffset
        return entries

    def list_processes(self) -> list[ProcessInfo]:
        try:
            entries = self._snapshot_entries()
            result: list[ProcessInfo] = []
            for pid, name, ct in entries:
                exe_path: str | None = None
                if self._query_paths and not is_anticheat_process(name):
                    exe_path = self._query_image_path_no_handle(pid)
                result.append(
                    ProcessInfo(pid=pid, name=name, exe_path=exe_path, create_time=ct)
                )
            return result
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"could not snapshot Windows processes: {exc}") from exc


def default_process_provider() -> ProcessProvider:
    """Return the safest process provider for the current OS."""
    if sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8:
        return WindowsSnapshotProcessProvider()
    return PsutilProcessProvider()
