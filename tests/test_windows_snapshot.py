from __future__ import annotations

import ctypes
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from achievement_tracker.discovery import DiscoveredGame, register_discovered
from achievement_tracker.processes import (
    ProcessInfo,
    WindowsSnapshotProcessProvider,
    default_process_provider,
    is_anticheat_process,
)
from achievement_tracker.registry import list_rules, load_matcher


def test_anticheat_blocklist_identifies_protected_games_without_false_positives() -> None:
    for ac in (
        "VALORANT-Win64-Shipping.exe",
        "VALORANT.exe",
        "vgtray.exe",
        "vgc.exe",
        "FortniteClient-Win64-Shipping.exe",
        "FortniteBootstrapper.exe",
        "EasyAntiCheat_EOS.exe",
        "BEService.exe",
        "r5apex.exe",
    ):
        assert is_anticheat_process(ac), f"expected {ac} to be blocklisted"

    for normal in (
        "ZenlessZoneZero.exe",
        "Lethal Company.exe",
        "PBZ.exe",
        "eldenring.exe",
        "python.exe",
        "explorer.exe",
    ):
        assert not is_anticheat_process(normal), f"unexpected blocklist hit for {normal}"


@pytest.mark.skipif(
    sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8,
    reason="Windows 64-bit snapshot provider test",
)
def test_windows_snapshot_provider_finds_self_without_openprocess() -> None:
    provider = default_process_provider()
    assert isinstance(provider, WindowsSnapshotProcessProvider)

    procs = provider.list_processes()
    mine = [p for p in procs if p.pid == os.getpid()]
    assert len(mine) == 1
    assert mine[0].name.lower().startswith("python")
    assert mine[0].create_time > 0
    assert mine[0].exe_path is not None

    # Strict snapshot-only mode returns exe_path=None for every process
    no_paths = WindowsSnapshotProcessProvider(query_paths=False).list_processes()
    assert any(p.pid == os.getpid() and p.exe_path is None for p in no_paths)


@pytest.mark.skipif(
    sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8,
    reason="Windows 64-bit snapshot provider test",
)
def test_windows_snapshot_skips_path_queries_for_anticheat_processes(monkeypatch) -> None:
    provider = WindowsSnapshotProcessProvider(query_paths=True)
    queried_pids: list[int] = []

    monkeypatch.setattr(
        provider,
        "_snapshot_entries",
        lambda: [
            (101, "VALORANT-Win64-Shipping.exe", 1700000000.0),
            (102, "vgtray.exe", 1700000001.0),
            (103, "FortniteClient-Win64-Shipping.exe", 1700000002.0),
            (200, "ZenlessZoneZero.exe", 1700000003.0),
        ],
    )

    def fake_query(pid: int) -> str | None:
        queried_pids.append(pid)
        return r"F:\HoYoPlay\games\ZenlessZoneZero Game\ZenlessZoneZero.exe"

    monkeypatch.setattr(provider, "_query_image_path_no_handle", fake_query)

    procs = provider.list_processes()
    by_pid = {p.pid: p for p in procs}
    # Anti-cheat processes must NEVER trigger per-PID queries and have exe_path=None
    assert queried_pids == [200]
    assert by_pid[101].exe_path is None
    assert by_pid[102].exe_path is None
    assert by_pid[103].exe_path is None
    assert by_pid[200].exe_path is not None


def test_register_discovered_uses_process_name_only_for_anticheat_games(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    fn_dir = tmp_path / "Epic Games" / "Fortnite"
    ship = fn_dir / "FortniteGame" / "Binaries" / "Win64" / "FortniteClient-Win64-Shipping.exe"
    boot = fn_dir / "FortniteGame" / "Binaries" / "Win64" / "FortniteBootstrapper.exe"
    ship.parent.mkdir(parents=True)
    ship.write_bytes(b"MZ")
    boot.write_bytes(b"MZ")

    disc = DiscoveredGame(
        title="Fortnite",
        title_source="manifest",
        launcher="Epic",
        install_dir=fn_dir,
        primary_exe=boot,
        candidate_exes=(boot, ship),
    )
    summary = register_discovered(conn, [disc], by_folder=True, clock=clock)
    assert len(summary.added) == 1
    gid = summary.added[0][0]
    rules = list_rules(conn, gid)
    assert len(rules) == 1
    assert rules[0].process_name == "FortniteClient-Win64-Shipping.exe"
    assert rules[0].install_dir is None

    # Matches even when exe_path is None (strict process-list-only detection)
    matcher = load_matcher(conn)
    assert matcher.match(
        ProcessInfo(pid=1, name="FortniteClient-Win64-Shipping.exe", exe_path=None, create_time=1.0)
    ) == {gid}
