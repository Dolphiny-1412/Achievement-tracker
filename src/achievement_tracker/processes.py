"""Process listing: the OS abstraction layer for game detection.

Everything above this module talks to a :class:`ProcessProvider`, never to
psutil or the OS directly. That keeps the session logic testable with
:class:`FakeProcessProvider` and lets a stricter provider be swapped in later
(for example a snapshot-only provider for anti-cheat titles).

Safety: providers only *list* processes. They never read process memory,
inject code, or write to another process.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Protocol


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
