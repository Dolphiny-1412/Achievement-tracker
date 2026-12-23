from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from achievement_tracker import db
from achievement_tracker.events import record_event
from achievement_tracker.registry import add_game
from achievement_tracker.timeutil import from_iso, to_iso


def test_connect_sets_foreign_keys_and_wal(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()


def test_migrate_fresh_database_reaches_latest_version(conn: sqlite3.Connection) -> None:
    latest = db.discover_migrations()[-1][0]
    assert db.schema_version(conn) == latest == 21
    session_cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert "last_seen_at" in session_cols
    exec_cols = {r["name"] for r in conn.execute("PRAGMA table_info(game_executables)")}
    assert "install_dir" in exec_cols
    ach_cols = {r["name"] for r in conn.execute("PRAGMA table_info(achievements)")}
    assert {
        "platform",
        "grade",
        "rarity_percent",
        "icon_path",
        "icon_locked_path",
        "is_hidden",
        "missable",
        "hint_tags",
        "pinned",
        "pinned_at",
        "how_to_earn",
        "how_to_earn_source",
        "progress_current",
        "progress_target",
        "progress_unit",
        "group_id",
        "group_name",
        "is_dlc",
    }.issubset(ach_cols)
    game_cols = {r["name"] for r in conn.execute("PRAGMA table_info(games)")}
    assert {"icon_url", "icon_path", "hero_path", "sidebar_icon_path", "status", "category", "hidden", "devices"}.issubset(game_cols)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "achievement_hints" in tables
    assert "game_platform_playtime" in tables


def test_migrate_is_idempotent(conn: sqlite3.Connection) -> None:
    assert db.migrate(conn) == 21
    assert db.migrate(conn) == 21


def test_migrate_v2_to_v3_preserves_existing_data(tmp_path: Path) -> None:
    """Upgrading a v2 DB with games, rules, sessions, and unlocks keeps every row."""
    v2_dir = tmp_path / "migs_v2"
    v2_dir.mkdir()
    for name in ("001_initial.sql", "002_session_heartbeat.sql"):
        (v2_dir / name).write_text((db.MIGRATIONS_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")

    conn = db.connect(tmp_path / "upgrade.db")
    try:
        assert db.migrate(conn, v2_dir) == 2
        cur = conn.execute("INSERT INTO games (name, created_at) VALUES ('ZZZ', '2026-01-01T00:00:00.000Z')")
        gid = cur.lastrowid
        conn.execute(
            "INSERT INTO game_executables (game_id, process_name, excluded, created_at) VALUES (?, 'ZZZ.exe', 0, '2026-01-01T00:00:00.000Z')",
            (gid,),
        )
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, last_seen_at) VALUES (?, '2026-01-01T00:00:00.000Z', '2026-01-01T00:10:00.000Z')",
            (gid,),
        )
        # Now upgrade to latest (v17) using real migrations directory
        assert db.migrate(conn) == 21
        rules = conn.execute("SELECT process_name, install_dir FROM game_executables").fetchall()
        assert [(r["process_name"], r["install_dir"]) for r in rules] == [("ZZZ.exe", None)]
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
        # New install_dir-only rules are now allowed by the relaxed CHECK constraint
        conn.execute(
            "INSERT INTO game_executables (game_id, install_dir, excluded, created_at) VALUES (?, 'F:/Games/ZZZ', 0, '2026-01-01T00:00:00.000Z')",
            (gid,),
        )
    finally:
        conn.close()


def test_failed_migration_rolls_back(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_ok.sql").write_text("CREATE TABLE a (x INTEGER);", encoding="utf-8")
    (migrations / "002_bad.sql").write_text(
        "CREATE TABLE b (y INTEGER);\nTHIS IS NOT SQL;", encoding="utf-8"
    )
    conn = db.connect(tmp_path / "t.db")
    try:
        with pytest.raises(db.MigrationError):
            db.migrate(conn, migrations)
        assert db.schema_version(conn) == 1
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "a" in tables
        assert "b" not in tables  # the half-applied migration was rolled back
        assert not conn.in_transaction
    finally:
        conn.close()


def test_refuses_database_newer_than_supported(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA user_version = 99")
    with pytest.raises(db.SchemaTooNewError):
        db.migrate(conn)


def test_migration_numbering_must_be_contiguous(tmp_path: Path) -> None:
    (tmp_path / "001_a.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "003_c.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(db.MigrationError):
        db.discover_migrations(tmp_path)


def test_badly_named_migration_rejected(tmp_path: Path) -> None:
    (tmp_path / "1-initial.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(db.MigrationError):
        db.discover_migrations(tmp_path)


def test_transaction_rolls_back_on_error(conn: sqlite3.Connection, clock) -> None:
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            add_game(conn, "Rolled Back", clock=clock)
            raise RuntimeError("boom")
    assert conn.execute("SELECT count(*) FROM games").fetchone()[0] == 0


def test_session_end_must_not_precede_start(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, ended_at, end_reason) VALUES (?, ?, ?, ?)",
            (game, "2026-01-02T00:00:00.000Z", "2026-01-01T00:00:00.000Z", "manual"),
        )


def test_only_one_active_session_per_game(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    insert = "INSERT INTO sessions (game_id, started_at) VALUES (?, ?)"
    conn.execute(insert, (game, "2026-01-01T00:00:00.000Z"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (game, "2026-01-01T01:00:00.000Z"))


def test_foreign_keys_enforced(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO sessions (game_id, started_at) VALUES (?, ?)",
            (12345, "2026-01-01T00:00:00.000Z"),
        )


def test_achievement_source_is_constrained(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO achievements (key, title, source, created_at) VALUES (?, ?, ?, ?)",
            ("k", "t", "made_up_source", "2026-01-01T00:00:00.000Z"),
        )


def test_global_achievement_keys_are_unique(conn: sqlite3.Connection) -> None:
    insert = "INSERT INTO achievements (game_id, key, title, source, created_at) VALUES (NULL, 'k', 't', 'tracker_auto', 'x')"
    conn.execute(insert)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert)


def test_one_unlock_per_achievement(conn: sqlite3.Connection) -> None:
    cur = conn.execute(
        "INSERT INTO achievements (key, title, source, created_at) VALUES ('k', 't', 'tracker_auto', 'x')"
    )
    insert = """
        INSERT INTO achievement_unlocks (achievement_id, unlocked_at, verification_level, origin, recorded_at)
        VALUES (?, 'x', 'rule_derived', 'rules_engine', 'x')
    """
    conn.execute(insert, (cur.lastrowid,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (cur.lastrowid,))


def test_unlock_verification_level_is_constrained(conn: sqlite3.Connection) -> None:
    cur = conn.execute(
        "INSERT INTO achievements (key, title, source, created_at) VALUES ('k', 't', 'tracker_auto', 'x')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO achievement_unlocks (achievement_id, unlocked_at, verification_level, origin, recorded_at)
            VALUES (?, 'x', 'trust_me', 'rules_engine', 'x')
            """,
            (cur.lastrowid,),
        )


def test_record_event_deduplicates_by_idempotency_key(conn: sqlite3.Connection, clock) -> None:
    first = record_event(
        conn, idempotency_key="abc", event_type="test", source="unit", payload={"n": 1}, clock=clock
    )
    second = record_event(
        conn, idempotency_key="abc", event_type="test", source="unit", payload={"n": 2}, clock=clock
    )
    assert first[1] is True
    assert second == (first[0], False)
    payload = conn.execute("SELECT payload FROM achievement_events").fetchone()[0]
    assert payload == '{"n":1}'  # the first delivery wins


def test_record_event_rejects_empty_key(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        record_event(conn, idempotency_key="  ", event_type="t", source="s")


def test_event_payload_must_be_json(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO achievement_events (idempotency_key, event_type, source, payload, occurred_at, received_at)
            VALUES ('k', 't', 's', 'not json', 'x', 'x')
            """
        )


def test_iso_round_trip_and_format(clock) -> None:
    text = to_iso(clock())
    assert text == "2026-01-01T12:00:00.000Z"
    assert from_iso(text) == clock()


def test_to_iso_rejects_naive_datetime() -> None:
    from datetime import datetime

    with pytest.raises(ValueError):
        to_iso(datetime(2026, 1, 1))
