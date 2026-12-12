"""UTC time helpers.

All timestamps are stored as text in one fixed format,
``YYYY-MM-DDTHH:MM:SS.mmmZ``. A fixed-width UTC format means plain string
comparison in SQL orders timestamps correctly, and nothing depends on the
machine's local timezone (which changes when a laptop travels).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """Current time as an aware UTC datetime, truncated to milliseconds."""
    return truncate_ms(datetime.now(timezone.utc))


def truncate_ms(dt: datetime) -> datetime:
    """Drop sub-millisecond precision so in-memory values equal stored ones."""
    return dt.replace(microsecond=(dt.microsecond // 1000) * 1000)


def to_iso(dt: datetime) -> str:
    """Format an aware datetime as ``YYYY-MM-DDTHH:MM:SS.mmmZ`` in UTC.

    Naive datetimes are rejected: guessing their timezone is exactly the kind
    of silent error that corrupts playtime totals.
    """
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("naive datetime; pass an aware datetime")
    dt = dt.astimezone(timezone.utc)
    return f"{dt:%Y-%m-%dT%H:%M:%S}.{dt.microsecond // 1000:03d}Z"


def from_iso(text: str) -> datetime:
    """Parse a timestamp produced by :func:`to_iso` back to an aware datetime."""
    if not text.endswith("Z"):
        raise ValueError(f"expected UTC timestamp ending in 'Z': {text!r}")
    return datetime.fromisoformat(text[:-1]).replace(tzinfo=timezone.utc)
