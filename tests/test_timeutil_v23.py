"""Phase 1 unit tests for canonical Gregorian UTC ms timestamp utilities."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from achievement_tracker.timeutil import (
    is_canonical_utc_ms,
    normalize_legacy_timestamp_to_utc_ms,
    parse_canonical_utc_ms,
)


@pytest.mark.parametrize(
    "valid_ts",
    [
        "2026-01-01T00:00:00.000Z",
        "2026-12-31T23:59:59.999Z",
        "2024-02-29T12:34:56.789Z",  # divisible by 4 leap year
        "2000-02-29T00:00:00.000Z",  # divisible by 400 leap year
        "0001-01-01T00:00:00.000Z",  # lower year boundary
        "9999-12-31T23:59:59.999Z",  # upper year boundary
        "2026-04-30T10:20:30.001Z",  # 30-day month upper bound
        "2026-02-28T23:59:59.999Z",
    ],
)
def test_canonical_utc_ms_accepts_valid_gregorian_dates(valid_ts: str) -> None:
    assert is_canonical_utc_ms(valid_ts) is True
    dt = parse_canonical_utc_ms(valid_ts)
    assert dt.tzinfo == timezone.utc


@pytest.mark.parametrize(
    "invalid_ts",
    [
        "2026-02-30T10:00:00.000Z",  # Feb 30
        "2026-02-29T10:00:00.000Z",  # non-leap year Feb 29
        "1900-02-29T10:00:00.000Z",  # century non-leap year Feb 29
        "2100-02-29T10:00:00.000Z",  # future century non-leap year Feb 29
        "2026-04-31T10:00:00.000Z",  # April 31
        "2026-06-31T10:00:00.000Z",  # June 31
        "2026-09-31T10:00:00.000Z",  # September 31
        "2026-11-31T10:00:00.000Z",  # November 31
        "2026-00-10T10:00:00.000Z",  # month 00
        "2026-13-10T10:00:00.000Z",  # month 13
        "2026-01-00T10:00:00.000Z",  # day 00
        "2026-01-32T10:00:00.000Z",  # day 32
        "2026-01-01T24:00:00.000Z",  # hour 24
        "2026-01-01T10:60:00.000Z",  # minute 60
        "2026-01-01T10:00:60.000Z",  # leap second 60
        "0000-01-01T00:00:00.000Z",  # year 0000
        "10000-01-01T00:00:00.000Z",  # 5-digit year
        "2026-01-01T00:00:00Z",  # missing ms
        "2026-01-01T00:00:00.0000Z",  # >3 fractional digits
        "2026-01-01T00:00:00.000+00:00",  # non-Z UTC offset
        "2026-01-01T00:00:00.000+02:00",  # non-UTC offset
        "2026-01-01T00:00:00.000",  # naive timestamp
        "2026-01-01 00:00:00.000Z",  # space instead of T
        "2026-01-01T00:00:00.000z",  # lowercase z
        " 2026-01-01T00:00:00.000Z ",  # whitespace padded
        "2026-01-01T00:00:00.000Z\n",  # trailing LF (must reject via \Z, not $)
        "2026-01-01T00:00:00.000Z\r\n",  # trailing CRLF
        "2026-01-01T00:00:00.000Z\t",  # trailing tab
        "2026-01-01T00:00:00.000Zextra",  # trailing suffix
        "\u0662\u0660\u0662\u0666-\u0660\u0661-\u0660\u0661T\u0660\u0660:\u0660\u0660:\u0660\u0660.\u0660\u0660\u0660Z",  # Arabic-Indic digits
        "\u0968\u0966\u0968\u096c-\u0966\u0967-\u0966\u0967T\u0966\u0966:\u0966\u0966:\u0966\u0966.\u0966\u0966\u0966Z",  # Devanagari digits
        "\uff12\uff10\uff12\uff16-\uff10\uff11-\uff10\uff11T\uff10\uff10:\uff10\uff10:\uff10\uff10.\uff10\uff10\uff10Z",  # fullwidth digits
        "",
        "not-a-timestamp",
    ],
)
def test_canonical_utc_ms_rejects_invalid_and_impossible_dates(invalid_ts: str) -> None:
    assert is_canonical_utc_ms(invalid_ts) is False
    with pytest.raises(ValueError):
        parse_canonical_utc_ms(invalid_ts)


def test_canonical_utc_ms_rejects_non_string() -> None:
    assert is_canonical_utc_ms(None) is False  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        parse_canonical_utc_ms(12345)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.000Z"),
        ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00.000Z"),
        ("2026-01-01T02:00:00+02:00", "2026-01-01T00:00:00.000Z"),
        ("2026-01-01T00:30:00+02:00", "2025-12-31T22:30:00.000Z"),
        ("2026-06-15T12:00:00.999999Z", "2026-06-15T12:00:00.999Z"),  # truncates, never rounds
        ("2026-06-15T12:00:00.1-05:30", "2026-06-15T17:30:00.100Z"),
        ("2024-02-29T01:00:00+02:00", "2024-02-28T23:00:00.000Z"),
    ],
)
def test_normalize_legacy_timestamp_converts_valid_offsets_to_utc_ms(
    raw: str, expected: str
) -> None:
    actual = normalize_legacy_timestamp_to_utc_ms(raw)
    assert actual == expected
    assert is_canonical_utc_ms(actual) is True


@pytest.mark.parametrize(
    "bad_raw",
    [
        "2026-01-01T12:00:00",  # naive (must NOT guess local timezone)
        "2026-01-01T12:00:00.000",  # naive with ms
        "2026-01-01",  # date-only
        "2026-02-30T12:00:00Z",  # impossible date
        "2026-02-29T12:00:00+02:00",  # non-leap Feb 29
        "1900-02-29T12:00:00Z",  # century non-leap Feb 29
        "2026-04-31T12:00:00Z",  # April 31
        "2026-01-01T12:00:60Z",  # leap second
        "0000-01-01T00:00:00Z",  # year 0000
        "0001-01-01T00:30:00+02:00",  # underflows below year 0001
        "9999-12-31T23:30:00-02:00",  # overflows above year 9999
        "2026-01-01T12:00:00+25:00",  # invalid offset
        "2026-01-01T00:00:00Z\n",  # trailing LF
        "2026-01-01T00:00:00+02:00\n",  # trailing LF with offset
        "2026-01-01T00:00:00Z\r\n",  # trailing CRLF
        "\u0662\u0660\u0662\u0666-\u0660\u0661-\u0660\u0661T\u0660\u0660:\u0660\u0660:\u0660\u0660Z",  # Arabic-Indic digits
        "\uff12\uff10\uff12\uff16-\uff10\uff11-\uff10\uff11T\uff10\uff10:\uff10\uff10:\uff10\uff10+00:00",  # fullwidth digits
        "",
        "garbage",
    ],
)
def test_normalize_legacy_timestamp_fails_closed_on_naive_or_invalid(bad_raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_legacy_timestamp_to_utc_ms(bad_raw)


def test_parse_canonical_utc_ms_exact_components() -> None:
    dt = parse_canonical_utc_ms("2026-07-04T09:15:30.456Z")
    assert dt == datetime(2026, 7, 4, 9, 15, 30, 456000, tzinfo=timezone.utc)
