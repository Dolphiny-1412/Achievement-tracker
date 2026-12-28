"""Phase 1 unit tests for Rev 11 Section 10.2 token-aware SQLite statement splitter."""

from __future__ import annotations

import sqlite3

import pytest

from achievement_tracker.sql_splitter import SqlSplitError, split_sql_statements


_REV11_GREGORIAN_TRIGGER_SQL = """
-- Standalone DDL plus Gregorian CASE-bearing trigger (CRLF & LF mixed)
CREATE TABLE demo_sessions (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT
);

CREATE /* comment between CREATE and TRIGGER */ TRIGGER demo_sessions_canonical_ts
BEFORE INSERT ON demo_sessions
WHEN (
    length(NEW.started_at) != 24
    OR CAST(substr(NEW.started_at, 9, 2) AS INTEGER) > CASE CAST(substr(NEW.started_at, 6, 2) AS INTEGER)
        WHEN 2 THEN CASE
            WHEN (CAST(substr(NEW.started_at, 1, 4) AS INTEGER) % 400 = 0)
              OR (CAST(substr(NEW.started_at, 1, 4) AS INTEGER) % 4 = 0
                  AND CAST(substr(NEW.started_at, 1, 4) AS INTEGER) % 100 != 0)
            THEN 29 ELSE 28 END
        WHEN 4 THEN 30 WHEN 6 THEN 30 WHEN 9 THEN 30 WHEN 11 THEN 30
        ELSE 31 END
) /* comment before BEGIN */ BEGIN
    SELECT CASE WHEN NEW.started_at IS NULL THEN RAISE(ABORT, 'null; not allowed') ELSE RAISE(ABORT, 'invalid Gregorian date; check calendar') END;
END;

CREATE TEMP -- line comment inside header
TRIGGER demo_sessions_no_reassign
BEFORE UPDATE OF id ON demo_sessions
BEGIN
    SELECT RAISE(ABORT, 'cannot reassign; immutable');
END;
"""


def test_split_preserves_nested_case_triggers_and_executes_in_memory() -> None:
    # Mix CRLF and LF to verify Windows line-ending fidelity
    crlf_sql = _REV11_GREGORIAN_TRIGGER_SQL.replace("\n", "\r\n")
    stmts = split_sql_statements(crlf_sql)
    assert len(stmts) == 3
    for stmt in stmts:
        assert sqlite3.complete_statement(stmt) is True

    # Execute every emitted statement individually against a disposable :memory: DB
    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        for stmt in stmts:
            conn.execute(stmt)
        # Valid leap-year date accepted
        conn.execute(
            "INSERT INTO demo_sessions (started_at) VALUES ('2024-02-29T12:00:00.000Z')"
        )
        # Invalid Feb 30 rejected by Gregorian trigger (proves trigger executed intact!)
        with pytest.raises(sqlite3.IntegrityError, match="invalid Gregorian date"):
            conn.execute(
                "INSERT INTO demo_sessions (started_at) VALUES ('2026-02-30T12:00:00.000Z')"
            )
        # Non-leap Feb 29 rejected
        with pytest.raises(sqlite3.IntegrityError, match="invalid Gregorian date"):
            conn.execute(
                "INSERT INTO demo_sessions (started_at) VALUES ('1900-02-29T12:00:00.000Z')"
            )
    finally:
        conn.close()


def test_split_handles_all_four_quote_styles_and_comments_with_semicolons() -> None:
    sql = (
        "-- leading comment with ; and END and CASE\r\n"
        "CREATE TABLE \"t;\"\"1\" ([col;1] TEXT, `col;``2` TEXT);\n"
        "/* block comment with ; BEGIN END CASE */\n"
        "INSERT INTO \"t;\"\"1\" VALUES ('a; ''END;'' b', 'x; y');\n"
        "SELECT 1; SELECT 2; SELECT 3;\n"
        "-- trailing comment only\n"
    )
    stmts = split_sql_statements(sql)
    assert len(stmts) == 5
    for s in stmts:
        assert sqlite3.complete_statement(s) is True

    conn = sqlite3.connect(":memory:", isolation_level=None)
    try:
        for s in stmts:
            conn.execute(s)
        row = conn.execute('SELECT [col;1], `col;``2` FROM "t;""1"').fetchone()
        assert row == ("a; 'END;' b", "x; y")
    finally:
        conn.close()


def test_split_handles_standalone_begin_commit_and_empty_input() -> None:
    assert split_sql_statements("   \r\n -- only comments\n /* block */ ") == []
    stmts = split_sql_statements("BEGIN IMMEDIATE; CREATE TABLE x(id INT); COMMIT;")
    assert stmts == ["BEGIN IMMEDIATE;", "CREATE TABLE x(id INT);", "COMMIT;"]


@pytest.mark.parametrize(
    ("bad_sql", "match"),
    [
        ("SELECT 'unterminated string;", "single-quoted"),
        ('SELECT "unterminated ident;', "double-quoted"),
        ("SELECT `unterminated backtick;", "backtick"),
        ("SELECT [unterminated bracket;", "bracket"),
        ("SELECT 1; /* unterminated comment", "block comment"),
        ("SELECT CASE WHEN 1=1 THEN 1;", "CASE"),
        ("CREATE TRIGGER t BEFORE INSERT ON x BEGIN SELECT 1;", "trigger"),
        ("CREATE TRIGGER t BEFORE INSERT ON x;", "TRIGGER header"),
        ("SELECT 1 END;", "unmatched END"),
        ("SELECT 1", "missing trailing semicolon"),
    ],
)
def test_split_fails_closed_on_unterminated_or_malformed_constructs(
    bad_sql: str, match: str
) -> None:
    with pytest.raises(SqlSplitError, match=match):
        split_sql_statements(bad_sql)
