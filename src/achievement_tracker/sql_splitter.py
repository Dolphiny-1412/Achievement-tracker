"""Token-aware SQLite statement splitter for Rev 11 Section 10.2 migrations.

Unlike naive ``;`` splitting (and unlike ``sqlite3.Connection.executescript()``,
which implicitly commits outer Python transactions), :func:`split_sql_statements`
tracks SQLite lexical constructs and distinguishes nested ``CASE ... END``
expressions from trigger-level ``BEGIN ... END`` blocks independently.

Note: ``sqlite3.complete_statement()`` checks statement completeness ONLY
(balanced quotes, comments, and trailing ``;``) — NOT SQL syntax or schema
validity. Actual SQL syntax and schema validity must be checked by executing
emitted statements against a disposable in-memory SQLite database.
"""

from __future__ import annotations

import sqlite3


class SqlSplitError(ValueError):
    """Raised fail-closed on unterminated or malformed SQL constructs."""


def _is_ident_start(ch: str) -> bool:
    return ch.isalpha() or ch == "_"


def _is_ident_part(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def split_sql_statements(sql_text: str) -> list[str]:
    """Split ``sql_text`` into individual complete SQLite statements.

    Handles:
    * Single-quoted strings (``'...'`` with doubled ``''`` escapes).
    * Double-quoted identifiers (``"..."`` with doubled ``""`` escapes).
    * Backtick-quoted identifiers (`` `...` `` with doubled `` `` `` escapes).
    * Bracket-quoted identifiers (``[...]``).
    * ``--`` line comments (LF and CRLF) and non-nesting ``/* ... */`` block
      comments, both treated strictly as whitespace between SQL tokens.
    * Independent ``case_depth`` and ``trigger_block_depth`` tracking so a
      nested ``CASE ... END`` inside a trigger ``WHEN (...)`` clause or
      ``BEGIN ... END`` body is never mistaken for the end of the trigger.
    * Multiple statements on one line.
    * Fail-closed rejection of unterminated strings, identifiers, block
      comments, ``CASE`` expressions, trigger headers/blocks, unmatched
      ``END``, and trailing non-comment text missing a terminating ``;``.
    """
    if not isinstance(sql_text, str):
        raise SqlSplitError("sql_text must be a string")

    n = len(sql_text)
    i = 0

    statements: list[str] = []
    buf: list[str] = []
    stmt_head_tokens: list[str] = []
    has_code_token = False
    in_create_trigger_header = False
    trigger_block_depth = 0
    case_depth = 0

    while i < n:
        ch = sql_text[i]

        # 1. -- line comment (handle both CRLF and LF)
        if ch == "-" and i + 1 < n and sql_text[i + 1] == "-":
            start = i
            i += 2
            while i < n and sql_text[i] != "\n":
                i += 1
            if i < n and sql_text[i] == "\n":
                i += 1
            buf.append(sql_text[start:i])
            continue

        # 2. /* ... */ block comment (non-nesting in SQLite)
        if ch == "/" and i + 1 < n and sql_text[i + 1] == "*":
            start = i
            end = sql_text.find("*/", i + 2)
            if end == -1:
                raise SqlSplitError("unterminated block comment /* ... */")
            i = end + 2
            buf.append(sql_text[start:i])
            continue

        # 3. Single-quoted string literal ('...' with '' escapes)
        if ch == "'":
            start = i
            i += 1
            closed = False
            while i < n:
                if sql_text[i] == "'":
                    if i + 1 < n and sql_text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise SqlSplitError("unterminated single-quoted string literal")
            has_code_token = True
            buf.append(sql_text[start:i])
            continue

        # 4. Double-quoted identifier ("..." with "" escapes)
        if ch == '"':
            start = i
            i += 1
            closed = False
            while i < n:
                if sql_text[i] == '"':
                    if i + 1 < n and sql_text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise SqlSplitError("unterminated double-quoted identifier")
            has_code_token = True
            buf.append(sql_text[start:i])
            continue

        # 5. Backtick-quoted identifier (`...` with `` escapes)
        if ch == "`":
            start = i
            i += 1
            closed = False
            while i < n:
                if sql_text[i] == "`":
                    if i + 1 < n and sql_text[i + 1] == "`":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise SqlSplitError("unterminated backtick-quoted identifier")
            has_code_token = True
            buf.append(sql_text[start:i])
            continue

        # 6. Bracket-quoted identifier ([...])
        if ch == "[":
            start = i
            end = sql_text.find("]", i + 1)
            if end == -1:
                raise SqlSplitError("unterminated bracket-quoted identifier [...]")
            i = end + 1
            has_code_token = True
            buf.append(sql_text[start:i])
            continue

        # 7. Whitespace
        if ch.isspace():
            buf.append(ch)
            i += 1
            continue

        # 8. Semicolon
        if ch == ";":
            buf.append(ch)
            i += 1
            if trigger_block_depth == 0 and case_depth == 0:
                if in_create_trigger_header:
                    raise SqlSplitError(
                        "unterminated CREATE TRIGGER header before semicolon"
                    )
                if has_code_token:
                    stmt = "".join(buf).strip()
                    if not sqlite3.complete_statement(stmt):
                        raise SqlSplitError(
                            f"emitted statement failed sqlite3.complete_statement(): {stmt[:80]!r}"
                        )
                    statements.append(stmt)
                buf.clear()
                stmt_head_tokens.clear()
                has_code_token = False
            continue

        # 9. ASCII identifier / SQL keyword (outside all protected constructs)
        if _is_ident_start(ch):
            start = i
            i += 1
            while i < n and _is_ident_part(sql_text[i]):
                i += 1
            word = sql_text[start:i]
            upper = word.upper()
            buf.append(word)
            has_code_token = True

            if len(stmt_head_tokens) < 3:
                stmt_head_tokens.append(upper)
                if trigger_block_depth == 0 and not in_create_trigger_header:
                    if stmt_head_tokens == ["CREATE", "TRIGGER"] or stmt_head_tokens in (
                        ["CREATE", "TEMP", "TRIGGER"],
                        ["CREATE", "TEMPORARY", "TRIGGER"],
                    ):
                        in_create_trigger_header = True

            if upper == "CASE":
                case_depth += 1
            elif upper == "BEGIN":
                if in_create_trigger_header and case_depth == 0:
                    trigger_block_depth = 1
                    in_create_trigger_header = False
            elif upper == "END":
                if case_depth > 0:
                    case_depth -= 1
                elif trigger_block_depth > 0:
                    trigger_block_depth -= 1
                else:
                    raise SqlSplitError("unexpected unmatched END keyword")
            continue

        # 10. Any other punctuation / digit / operator
        has_code_token = True
        buf.append(ch)
        i += 1

    # Fail-closed EOF validation
    if case_depth != 0:
        raise SqlSplitError(f"unterminated CASE expression (open depth={case_depth})")
    if in_create_trigger_header:
        raise SqlSplitError("unterminated CREATE TRIGGER header at EOF")
    if trigger_block_depth != 0:
        raise SqlSplitError(
            f"unterminated trigger BEGIN ... END block at EOF (depth={trigger_block_depth})"
        )
    if has_code_token:
        trailing = "".join(buf).strip()
        raise SqlSplitError(
            f"unterminated SQL statement missing trailing semicolon: {trailing[:80]!r}"
        )

    return statements
