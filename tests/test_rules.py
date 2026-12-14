from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from achievement_tracker.cli import main as cli_main
from achievement_tracker.processes import FakeProcessProvider, ProcessInfo
from achievement_tracker.registry import add_executable, add_game
from achievement_tracker.rules import (
    RuleValidationError,
    SessionFact,
    evaluate_rules,
    load_default_rules,
    load_rules_file,
    parse_rules,
    parse_rules_json,
)
from achievement_tracker.sessions import SessionTracker
from achievement_tracker.timeutil import to_iso
from achievement_tracker.unlocks import (
    RULE_ORIGIN,
    RULE_SOURCE,
    RULE_VERIFICATION_LEVEL,
    evaluate_database,
    list_unlocks,
    record_rule_matches,
)


def utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc)


def fact(sid: int, gid: int, start: datetime, seconds: float, end_reason: str | None = "process_exit") -> SessionFact:
    return SessionFact(sid, gid, start, start + timedelta(seconds=seconds), end_reason)


# -- Rule loading & validation ------------------------------------------------


def test_default_rules_load_cleanly() -> None:
    rules = load_default_rules()
    assert len(rules) >= 6
    keys = {(r.scope, r.key) for r in rules}
    assert ("per_game", "first_launch") in keys
    assert ("per_game", "playtime_1h") in keys
    assert ("per_game", "streak_7d") in keys
    assert ("global", "global_first_session") in keys


@pytest.mark.parametrize(
    "doc",
    [
        [],  # root not object
        {"schema_version": 2, "rules": []},  # unsupported version
        {"schema_version": True, "rules": []},  # bool is not version 1
        {"schema_version": 1, "rules": [], "extra": 1},  # unknown top-level field
        {"schema_version": 1, "rules": "nope"},  # rules not a list
        {"schema_version": 1, "rules": [123]},  # rule not an object
        {"schema_version": 1, "rules": [{"key": "", "title": "T", "condition": {"type": "first_launch"}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": " ", "condition": {"type": "first_launch"}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "scope": "invalid", "condition": {"type": "first_launch"}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "unknown": 1, "condition": {"type": "first_launch"}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "eval", "expr": "1+1"}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "first_launch", "extra": 1}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "total_playtime_seconds"}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "total_playtime_seconds", "min_seconds": 0}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "total_playtime_seconds", "min_seconds": -5}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "total_playtime_seconds", "min_seconds": True}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "total_playtime_seconds", "min_seconds": float("inf")}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "session_count", "min_sessions": 0}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "session_count", "min_sessions": True}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "session_count", "min_sessions": 2, "min_session_seconds": -1}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "daily_streak", "min_days": 0}}]},
        {"schema_version": 1, "rules": [{"key": "k", "title": "T", "condition": {"type": "daily_streak", "min_days": False}}]},
        {
            "schema_version": 1,
            "rules": [
                {"key": "dup", "title": "A", "scope": "per_game", "condition": {"type": "first_launch"}},
                {"key": "dup", "title": "B", "scope": "per_game", "condition": {"type": "first_launch"}},
            ],
        },
    ],
)
def test_invalid_rules_rejected(doc) -> None:
    with pytest.raises(RuleValidationError):
        parse_rules(doc)


def test_invalid_json_and_missing_file_rejected(tmp_path: Path) -> None:
    with pytest.raises(RuleValidationError):
        parse_rules_json("{not valid json")
    with pytest.raises(RuleValidationError):
        load_rules_file(tmp_path / "missing.json")


# -- Pure evaluation (no DB touched) ------------------------------------------


def test_first_launch_and_global_scope() -> None:
    rules = parse_rules(
        {
            "schema_version": 1,
            "rules": [
                {"key": "first", "title": "First", "scope": "per_game", "condition": {"type": "first_launch"}},
                {"key": "g_first", "title": "Any", "scope": "global", "condition": {"type": "first_launch"}},
            ],
        }
    )
    assert evaluate_rules(rules, [], game_ids=[1]) == []
    sessions = [
        fact(2, 1, utc(2026, 1, 2, 10), 60),
        fact(1, 1, utc(2026, 1, 1, 10), 60),
    ]
    matches = evaluate_rules(rules, sessions, game_ids=[1, 2])
    by_key = {(m.rule.key, m.game_id): m for m in matches}
    assert set(by_key.keys()) == {("first", 1), ("g_first", None)}
    assert by_key[("first", 1)].unlocked_at == utc(2026, 1, 1, 10)
    assert by_key[("g_first", None)].unlocked_at == utc(2026, 1, 1, 10)


def test_total_playtime_computes_exact_crossing_time() -> None:
    rules = parse_rules(
        {
            "schema_version": 1,
            "rules": [
                {
                    "key": "one_hour",
                    "title": "1h",
                    "scope": "per_game",
                    "condition": {"type": "total_playtime_seconds", "min_seconds": 3600},
                }
            ],
        }
    )
    sessions = [
        fact(1, 1, utc(2026, 1, 1, 10, 0), 2000),  # total 2000s
        fact(2, 1, utc(2026, 1, 2, 12, 0), 3000),  # crosses 3600s at +1600s (12:26:40)
    ]
    matches = evaluate_rules(rules, sessions)
    assert len(matches) == 1
    assert matches[0].unlocked_at == utc(2026, 1, 2, 12, 26, 40)
    assert matches[0].evidence["crossing_session_id"] == 2


def test_session_count_with_min_duration_filter() -> None:
    rules = parse_rules(
        {
            "schema_version": 1,
            "rules": [
                {
                    "key": "three_real",
                    "title": "3 Real Sessions",
                    "scope": "per_game",
                    "condition": {"type": "session_count", "min_sessions": 3, "min_session_seconds": 60},
                }
            ],
        }
    )
    sessions = [
        fact(1, 1, utc(2026, 1, 1, 10), 10),   # too short
        fact(2, 1, utc(2026, 1, 1, 11), 120),  # #1
        fact(3, 1, utc(2026, 1, 2, 11), 60),   # #2
    ]
    assert evaluate_rules(rules, sessions) == []
    sessions.append(fact(4, 1, utc(2026, 1, 3, 11), 90))  # #3
    matches = evaluate_rules(rules, sessions)
    assert len(matches) == 1
    assert matches[0].unlocked_at == utc(2026, 1, 3, 11)


def test_daily_streak_broken_vs_achieved_and_midnight_crossing() -> None:
    rules = parse_rules(
        {
            "schema_version": 1,
            "rules": [
                {
                    "key": "streak3",
                    "title": "3 Days",
                    "scope": "per_game",
                    "condition": {"type": "daily_streak", "min_days": 3},
                }
            ],
        }
    )
    # Days 1, 2, gap on 3, then 4 -> max streak is 2
    broken = [
        fact(1, 1, utc(2026, 1, 1, 10), 60),
        fact(2, 1, utc(2026, 1, 2, 10), 60),
        fact(3, 1, utc(2026, 1, 4, 10), 60),
    ]
    assert evaluate_rules(rules, broken) == []

    # Session on day 5 starting 23:30Z for 1 hour touches BOTH day 5 and day 6 -> days 4, 5, 6!
    with_midnight = broken + [fact(4, 1, utc(2026, 1, 5, 23, 30), 3600)]
    matches = evaluate_rules(rules, with_midnight)
    assert len(matches) == 1
    assert matches[0].unlocked_at == utc(2026, 1, 6, 0, 0, 0)
    assert matches[0].evidence["streak_end_utc_day"] == "2026-01-06"


# -- Database recording, provenance, idempotency, recovery --------------------


def test_evaluate_database_records_provenance_and_is_idempotent(conn: sqlite3.Connection, clock) -> None:
    gid = add_game(conn, "Zenless Zone Zero", clock=clock)
    add_executable(conn, gid, process_name="ZenlessZoneZero.exe", clock=clock)
    provider = FakeProcessProvider([ProcessInfo(10, "ZenlessZoneZero.exe", None, 100.0)])
    tracker = SessionTracker(conn, provider, clock=clock)
    tracker.poll()
    clock.advance(600)
    tracker.poll()

    first = evaluate_database(conn, clock=clock)
    keys = {(u.game_id, u.key) for u in first}
    assert keys == {(gid, "first_launch"), (None, "global_first_session")}
    for u in first:
        assert u.source == RULE_SOURCE == "tracker_auto"
        assert u.verification_level == RULE_VERIFICATION_LEVEL == "rule_derived"
        assert u.origin == RULE_ORIGIN == "rules_engine"
        assert u.event_id is not None

    # Second run (and even direct duplicate record_rule_matches) must be harmless.
    clock.advance(60)
    second = evaluate_database(conn, clock=clock)
    assert second == []
    assert conn.execute("SELECT count(*) FROM achievement_unlocks").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM achievement_events").fetchone()[0] == 2
    # Original recorded_at is preserved
    stored = list_unlocks(conn)
    assert {u.recorded_at for u in stored} == {u.recorded_at for u in first}


def test_rule_unlocks_never_collide_with_platform_import(conn: sqlite3.Connection, clock) -> None:
    gid = add_game(conn, "Elden Ring Nightreign", clock=clock)
    # Pre-existing official Steam import sharing the same key "first_launch"
    cur = conn.execute(
        """
        INSERT INTO achievements (game_id, key, title, source, created_at)
        VALUES (?, 'first_launch', 'Official First Launch', 'platform_import', ?)
        """,
        (gid, to_iso(clock())),
    )
    conn.execute(
        """
        INSERT INTO achievement_unlocks
            (achievement_id, unlocked_at, verification_level, origin, recorded_at)
        VALUES (?, ?, 'platform_verified', 'platform_import', ?)
        """,
        (cur.lastrowid, to_iso(clock()), to_iso(clock())),
    )
    conn.execute(
        "INSERT INTO sessions (game_id, started_at, last_seen_at) VALUES (?, ?, ?)",
        (gid, to_iso(clock()), to_iso(clock())),
    )

    newly = evaluate_database(conn, clock=clock)
    assert any(u.key == "first_launch" and u.source == "tracker_auto" for u in newly)
    all_game_unlocks = list_unlocks(conn, game_id=gid)
    assert {u.source for u in all_game_unlocks} == {"platform_import", "tracker_auto"}


def test_threshold_crossed_during_recovered_interrupted_session(conn: sqlite3.Connection, clock) -> None:
    """A 70-minute session interrupted by crash/reboot unlocks 1h, NOT 5h."""
    gid = add_game(conn, "Lethal Company", clock=clock)
    add_executable(conn, gid, process_name="Lethal Company.exe", clock=clock)
    proc = ProcessInfo(55, "Lethal Company.exe", None, 100.0)
    provider = FakeProcessProvider([proc])

    t1 = SessionTracker(conn, provider, clock=clock)
    start_time = clock()
    t1.poll()
    clock.advance(4200)  # 70 minutes observed
    t1.poll()

    # Machine reboots / sleeps 10 hours; game is no longer running on restart.
    provider.processes = []
    clock.advance(36000)
    t2 = SessionTracker(conn, provider, clock=clock)
    rec = t2.recover()
    assert len(rec.interrupted) == 1

    rules = parse_rules(
        {
            "schema_version": 1,
            "rules": [
                {"key": "h1", "title": "1h", "scope": "per_game", "condition": {"type": "total_playtime_seconds", "min_seconds": 3600}},
                {"key": "h5", "title": "5h", "scope": "per_game", "condition": {"type": "total_playtime_seconds", "min_seconds": 18000}},
            ],
        }
    )
    unlocked = evaluate_database(conn, rules=rules, clock=clock)
    assert [u.key for u in unlocked] == ["h1"]
    # Exact unlock timestamp is 1h after start, inside the interrupted session
    assert unlocked[0].unlocked_at == to_iso(start_time + timedelta(seconds=3600))


def test_threshold_crossed_during_adopted_session(conn: sqlite3.Connection, clock) -> None:
    """A session adopted across tracker restart crosses the threshold after adoption."""
    gid = add_game(conn, "Lethal Company", clock=clock)
    add_executable(conn, gid, process_name="Lethal Company.exe", clock=clock)
    proc = ProcessInfo(77, "Lethal Company.exe", None, 200.0)
    provider = FakeProcessProvider([proc])

    t1 = SessionTracker(conn, provider, clock=clock)
    t1.poll()
    clock.advance(2000)
    t1.poll()
    assert [u.key for u in evaluate_database(conn, clock=clock)] == ["first_launch", "global_first_session"]

    # Tracker restarts while game keeps running -> recover() adopts session
    t2 = SessionTracker(conn, provider, clock=clock)
    assert len(t2.recover().adopted) == 1
    clock.advance(1700)  # total observed = 3700s > 3600s
    t2.poll()

    newly = evaluate_database(conn, clock=clock)
    assert [u.key for u in newly] == ["playtime_1h"]


def test_record_rule_matches_empty_is_noop(conn: sqlite3.Connection) -> None:
    assert record_rule_matches(conn, []) == []


# -- CLI integration ----------------------------------------------------------


def test_cli_monitor_evaluate_and_achievements(db_path: Path, tmp_path: Path, capsys) -> None:
    assert cli_main(["--db", str(db_path), "add-game", "G", "--process", "g.exe"]) == 0
    provider = FakeProcessProvider([ProcessInfo(1, "g.exe", None, 1.0)])
    # monitor --once without --rules records the session without unlocking starter trial milestones
    assert cli_main(["--db", str(db_path), "monitor", "--once"], provider_factory=lambda: provider) == 0
    out = capsys.readouterr().out
    assert "started session 1: G" in out
    assert "First Launch" not in out

    # Explicit `evaluate` still evaluates declarative rules cleanly and idempotently
    assert cli_main(["--db", str(db_path), "evaluate"]) == 0
    eval_out = capsys.readouterr().out
    assert "unlocked:" in eval_out
    assert "First Launch" in eval_out

    assert cli_main(["--db", str(db_path), "evaluate"]) == 0
    assert "no new achievements unlocked" in capsys.readouterr().out

    # Listing achievements shows provenance
    assert cli_main(["--db", str(db_path), "achievements", "--game", "G"]) == 0
    ach_out = capsys.readouterr().out
    assert "First Launch" in ach_out
    assert "source=tracker_auto" in ach_out
    assert "verification=rule_derived" in ach_out
    assert "origin=rules_engine" in ach_out

    # Invalid custom rules file returns exit code 2
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": 1, "rules": [{"key": "x", "title": "X", "condition": {"type": "eval"}}]}), encoding="utf-8")
    assert cli_main(["--db", str(db_path), "evaluate", "--rules", str(bad)]) == 2
    assert "unsupported condition type" in capsys.readouterr().err
