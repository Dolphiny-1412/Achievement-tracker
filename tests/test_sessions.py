from __future__ import annotations

import sqlite3

import pytest

from achievement_tracker.processes import FakeProcessProvider, ProcessInfo
from achievement_tracker.registry import add_executable, add_game
from achievement_tracker.sessions import SessionTracker, playtime_seconds
from achievement_tracker.timeutil import to_iso

GAME_PROC = ProcessInfo(pid=4242, name="Game.exe", exe_path=r"C:\Games\Game.exe", create_time=1000.0)


@pytest.fixture
def game(conn: sqlite3.Connection, clock) -> int:
    game_id = add_game(conn, "Game", clock=clock)
    add_executable(conn, game_id, process_name="Game.exe", clock=clock)
    return game_id


@pytest.fixture
def provider() -> FakeProcessProvider:
    return FakeProcessProvider()


@pytest.fixture
def tracker(conn, provider, clock, game) -> SessionTracker:
    t = SessionTracker(conn, provider, clock=clock, end_grace_seconds=10)
    assert t.recover().error is None
    return t


def sessions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM sessions ORDER BY id").fetchall()


def test_no_session_without_matching_process(tracker, provider, conn) -> None:
    provider.processes = [ProcessInfo(1, "notepad.exe", None, 1.0)]
    result = tracker.poll()
    assert result.started == [] and result.error is None
    assert sessions(conn) == []


def test_session_starts_on_match(tracker, provider, conn, clock, game) -> None:
    provider.processes = [GAME_PROC]
    result = tracker.poll()
    assert len(result.started) == 1
    row = sessions(conn)[0]
    assert row["game_id"] == game
    assert row["started_at"] == to_iso(clock())
    assert row["ended_at"] is None
    assert (row["pid"], row["process_create_time"]) == GAME_PROC.identity


def test_heartbeat_updates_last_seen(tracker, provider, conn, clock) -> None:
    provider.processes = [GAME_PROC]
    tracker.poll()
    clock.advance(5)
    tracker.poll()
    assert sessions(conn)[0]["last_seen_at"] == to_iso(clock())
    assert len(sessions(conn)) == 1


def test_session_ends_after_grace_at_last_seen(tracker, provider, conn, clock) -> None:
    provider.processes = [GAME_PROC]
    tracker.poll()
    clock.advance(60)
    tracker.poll()
    last_seen = to_iso(clock())

    provider.processes = []
    clock.advance(5)
    assert tracker.poll().ended == []  # still inside the grace period
    assert sessions(conn)[0]["ended_at"] is None

    clock.advance(6)
    result = tracker.poll()
    assert len(result.ended) == 1
    row = sessions(conn)[0]
    assert row["ended_at"] == last_seen  # not the time we noticed
    assert row["end_reason"] == "process_exit"
    assert playtime_seconds(conn) == pytest.approx(60)


def test_game_restart_within_grace_continues_session(tracker, provider, conn, clock) -> None:
    provider.processes = [GAME_PROC]
    tracker.poll()
    provider.processes = []
    clock.advance(4)
    tracker.poll()
    restarted = ProcessInfo(5000, "Game.exe", None, 2000.0)
    provider.processes = [restarted]
    clock.advance(4)
    tracker.poll()
    rows = sessions(conn)
    assert len(rows) == 1
    assert rows[0]["ended_at"] is None
    assert rows[0]["pid"] == 5000  # tracked process follows the live one


def test_provider_failure_changes_nothing(tracker, provider, conn, clock) -> None:
    provider.processes = [GAME_PROC]
    tracker.poll()
    before = [dict(r) for r in sessions(conn)]
    provider.fail = True
    clock.advance(120)  # far beyond the grace period
    result = tracker.poll()
    assert result.error is not None
    assert [dict(r) for r in sessions(conn)] == before
    provider.fail = False
    clock.advance(1)
    tracker.poll()
    assert sessions(conn)[0]["ended_at"] is None  # game still running: session survived


def test_ambiguous_process_is_pending_not_started(conn, provider, clock) -> None:
    a = add_game(conn, "A", clock=clock)
    b = add_game(conn, "B", clock=clock)
    add_executable(conn, a, process_name="shared.exe", clock=clock)
    add_executable(conn, b, process_name="shared.exe", clock=clock)
    tracker = SessionTracker(conn, provider, clock=clock)
    shared = ProcessInfo(7, "shared.exe", None, 1.0)
    provider.processes = [shared]
    result = tracker.poll()
    assert result.started == []
    assert tracker.pending == {shared.identity: frozenset({a, b})}
    assert sessions(conn) == []


def test_two_processes_one_game_one_session(tracker, provider, conn) -> None:
    provider.processes = [
        ProcessInfo(10, "Game.exe", None, 50.0),
        ProcessInfo(11, "Game.exe", None, 40.0),
    ]
    tracker.poll()
    rows = sessions(conn)
    assert len(rows) == 1
    assert rows[0]["pid"] == 11  # oldest process is the primary


def test_new_rules_are_picked_up_without_restart(tracker, provider, conn, clock) -> None:
    provider.processes = [ProcessInfo(9, "Late.exe", None, 1.0)]
    tracker.poll()
    assert sessions(conn) == []
    late = add_game(conn, "Late", clock=clock)
    add_executable(conn, late, process_name="Late.exe", clock=clock)
    tracker.poll()
    assert sessions(conn)[0]["game_id"] == late


def test_recover_adopts_session_of_same_running_process(conn, provider, clock, game) -> None:
    provider.processes = [GAME_PROC]
    first = SessionTracker(conn, provider, clock=clock)
    first.poll()
    clock.advance(30)
    first.poll()

    # Simulate a tracker crash and restart while the game keeps running.
    second = SessionTracker(conn, provider, clock=clock)
    clock.advance(2)
    result = second.recover()
    assert result.adopted == [sessions(conn)[0]["id"]]
    assert result.interrupted == []
    second.poll()
    assert len(sessions(conn)) == 1
    assert sessions(conn)[0]["ended_at"] is None


def test_recover_closes_orphan_as_interrupted_at_last_seen(conn, provider, clock, game) -> None:
    provider.processes = [GAME_PROC]
    first = SessionTracker(conn, provider, clock=clock)
    first.poll()
    clock.advance(30)
    first.poll()
    last_seen = to_iso(clock())

    provider.processes = []  # machine rebooted; game no longer running
    clock.advance(3600)
    second = SessionTracker(conn, provider, clock=clock)
    result = second.recover()
    assert len(result.interrupted) == 1
    row = sessions(conn)[0]
    assert row["ended_at"] == last_seen
    assert row["end_reason"] == "interrupted"
    assert playtime_seconds(conn) == pytest.approx(30)  # the offline hour is not counted


def test_recover_does_not_adopt_recycled_pid(conn, provider, clock, game) -> None:
    provider.processes = [GAME_PROC]
    SessionTracker(conn, provider, clock=clock).poll()
    # Same pid, different create time: a different process reusing the pid.
    provider.processes = [ProcessInfo(GAME_PROC.pid, "Game.exe", None, 9999.0)]
    clock.advance(60)
    second = SessionTracker(conn, provider, clock=clock)
    result = second.recover()
    assert result.adopted == []
    assert len(result.interrupted) == 1
    second.poll()
    rows = sessions(conn)
    assert len(rows) == 2
    assert rows[1]["ended_at"] is None


def test_recover_with_failing_provider_changes_nothing(conn, provider, clock, game) -> None:
    provider.processes = [GAME_PROC]
    SessionTracker(conn, provider, clock=clock).poll()
    before = [dict(r) for r in sessions(conn)]
    provider.fail = True
    second = SessionTracker(conn, provider, clock=clock)
    assert second.recover().error is not None
    assert second.poll().error is not None
    assert [dict(r) for r in sessions(conn)] == before


def test_poll_recovers_automatically_if_not_done(conn, provider, clock, game) -> None:
    provider.processes = [GAME_PROC]
    t = SessionTracker(conn, provider, clock=clock)
    assert len(t.poll().started) == 1


def test_playtime_counts_open_session_to_last_heartbeat(tracker, provider, conn, clock, game) -> None:
    provider.processes = [GAME_PROC]
    tracker.poll()
    clock.advance(90)
    tracker.poll()
    clock.advance(1000)  # no poll: unobserved time is not counted
    assert playtime_seconds(conn, game) == pytest.approx(90)


def test_negative_grace_rejected(conn, provider) -> None:
    with pytest.raises(ValueError):
        SessionTracker(conn, provider, end_grace_seconds=-1)
