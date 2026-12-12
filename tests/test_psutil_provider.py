"""Tests against the real OS process list (psutil). Skipped if psutil is absent."""

from __future__ import annotations

import os
import sys

import pytest

psutil = pytest.importorskip("psutil")

from achievement_tracker.processes import ProcessInfo, ProviderError, PsutilProcessProvider  # noqa: E402


def test_lists_current_process() -> None:
    procs = PsutilProcessProvider().list_processes()
    assert procs, "expected at least one process"
    assert all(isinstance(p, ProcessInfo) for p in procs)
    me = [p for p in procs if p.pid == os.getpid()]
    assert len(me) == 1
    assert me[0].name.lower().startswith("python")
    assert me[0].create_time > 0


def _comparable(path: str) -> str:
    # Drop the drive: in restricted environments (e.g. sandboxes) psutil
    # cannot map the NT volume to a drive letter and returns "\Users\...".
    return os.path.normcase(os.path.splitdrive(os.path.normpath(path))[1])


def test_current_process_exe_path_matches_interpreter() -> None:
    me = next(p for p in PsutilProcessProvider().list_processes() if p.pid == os.getpid())
    # Our own process is never protected, so its path must be visible.
    assert me.exe_path is not None
    # On Windows, .venv\Scripts\python.exe is a redirector that launches the
    # base interpreter as a child, so the running process is
    # sys._base_executable, not sys.executable.
    candidates = {sys.executable, getattr(sys, "_base_executable", sys.executable)}
    assert _comparable(me.exe_path) in {_comparable(c) for c in candidates}


def test_identity_is_stable_between_snapshots() -> None:
    provider = PsutilProcessProvider()
    first = next(p for p in provider.list_processes() if p.pid == os.getpid())
    second = next(p for p in provider.list_processes() if p.pid == os.getpid())
    assert first.identity == second.identity


def test_listing_failure_becomes_provider_error(monkeypatch) -> None:
    provider = PsutilProcessProvider()

    def broken(*args, **kwargs):
        raise OSError("simulated OS failure")

    monkeypatch.setattr(provider._psutil, "process_iter", broken)
    with pytest.raises(ProviderError):
        provider.list_processes()
