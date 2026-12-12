"""Recording raw achievement events (operation (d): recording).

This module only records; it does not decide whether an event is genuine
(verification) or what it unlocks (achievement detection). Keeping those
apart means a buggy rule can be fixed and re-run over the recorded events.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Mapping

from .timeutil import Clock, to_iso, utc_now

MAX_KEY_LENGTH = 200


def record_event(
    conn: sqlite3.Connection,
    *,
    idempotency_key: str,
    event_type: str,
    source: str,
    payload: Mapping[str, Any] | None = None,
    game_id: int | None = None,
    occurred_at: datetime | None = None,
    clock: Clock = utc_now,
) -> tuple[int, bool]:
    """Insert an event unless one with the same idempotency key exists.

    Returns ``(event_id, created)``. ``created`` is False when the event was
    already recorded, in which case the stored row is left untouched (the
    first delivery wins). This makes retries from connectors safe.
    """
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError("idempotency_key must be a non-empty string")
    if len(idempotency_key) > MAX_KEY_LENGTH:
        raise ValueError(f"idempotency_key longer than {MAX_KEY_LENGTH} characters")
    if not event_type or not event_type.strip():
        raise ValueError("event_type must be a non-empty string")
    if not source or not source.strip():
        raise ValueError("source must be a non-empty string")

    received = clock()
    body = json.dumps(dict(payload or {}), sort_keys=True, separators=(",", ":"))
    cur = conn.execute(
        """
        INSERT INTO achievement_events
            (idempotency_key, game_id, event_type, source, payload, occurred_at, received_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (idempotency_key) DO NOTHING
        """,
        (
            idempotency_key,
            game_id,
            event_type,
            source,
            body,
            to_iso(occurred_at or received),
            to_iso(received),
        ),
    )
    if cur.rowcount == 1:
        return int(cur.lastrowid), True
    row = conn.execute(
        "SELECT id FROM achievement_events WHERE idempotency_key = ?", (idempotency_key,)
    ).fetchone()
    return int(row[0]), False
