"""UTC time helpers.

All timestamps are stored as text in one fixed format,
``YYYY-MM-DDTHH:MM:SS.mmmZ``. A fixed-width UTC format means plain string
comparison in SQL orders timestamps correctly, and nothing depends on the
machine's local timezone (which changes when a laptop travels).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Callable

Clock = Callable[[], datetime]

_CANONICAL_UTC_MS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\.(\d{3})Z\Z",
    re.ASCII,
)
_LEGACY_ISO_WITH_TZ_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})\Z",
    re.ASCII,
)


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


def is_canonical_utc_ms(text: str) -> bool:
    """Return True iff ``text`` is a valid Gregorian canonical UTC ms timestamp.

    Required format: ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (24 chars, year ``0001``–``9999``,
    exact Gregorian calendar validity, rejecting leap second ``60``, Feb 30,
    non-leap Feb 29, Apr 31, naive strings, non-UTC offsets, and >3 ms digits).
    """
    if not isinstance(text, str):
        return False
    m = _CANONICAL_UTC_MS_RE.match(text)
    if m is None:
        return False
    year, month, day, hour, minute, second, ms = (int(g) for g in m.groups())
    if year < 1:
        return False
    try:
        datetime(year, month, day, hour, minute, second, ms * 1000, tzinfo=timezone.utc)
    except ValueError:
        return False
    return True


def parse_canonical_utc_ms(text: str) -> datetime:
    """Parse a canonical ``YYYY-MM-DDTHH:MM:SS.mmmZ`` string to an aware UTC datetime.

    Raises :class:`ValueError` on any format or Gregorian calendar violation.
    """
    if not isinstance(text, str):
        raise ValueError(f"canonical UTC timestamp must be a string, got {type(text).__name__}")
    m = _CANONICAL_UTC_MS_RE.match(text)
    if m is None:
        raise ValueError(
            f"timestamp is not canonical YYYY-MM-DDTHH:MM:SS.mmmZ: {text!r}"
        )
    year, month, day, hour, minute, second, ms = (int(g) for g in m.groups())
    if year < 1:
        raise ValueError(f"invalid Gregorian year 0000 in timestamp: {text!r}")
    return datetime(year, month, day, hour, minute, second, ms * 1000, tzinfo=timezone.utc)


def normalize_legacy_timestamp_to_utc_ms(text: str) -> str:
    """Normalize a legacy ISO-8601 timestamp with explicit timezone to canonical UTC ms.

    Accepts ``YYYY-MM-DDTHH:MM:SS[.f{1,6}](Z|±HH:MM)`` with a valid Gregorian
    calendar date, converts to UTC, and truncates sub-millisecond digits to
    ``YYYY-MM-DDTHH:MM:SS.mmmZ``. Fails closed (:class:`ValueError`) on naive
    timestamps (never guessing local timezone), impossible calendar dates,
    malformed strings, or year underflow/overflow.
    """
    if not isinstance(text, str):
        raise ValueError(f"timestamp must be a string, got {type(text).__name__}")
    m = _LEGACY_ISO_WITH_TZ_RE.match(text)
    if m is None:
        raise ValueError(
            f"cannot normalize timestamp without explicit timezone and valid ISO-8601 format: {text!r}"
        )
    year = int(m.group(1))
    if year < 1:
        raise ValueError(f"invalid Gregorian year 0000 in timestamp: {text!r}")
    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError(f"naive timestamp cannot be normalized safely: {text!r}")
        utc_dt = dt.astimezone(timezone.utc)
        canonical = to_iso(utc_dt)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"invalid legacy timestamp {text!r}: {exc}") from exc
    if not is_canonical_utc_ms(canonical):
        raise ValueError(f"normalized timestamp is not canonical UTC ms: {canonical!r}")
    return canonical
