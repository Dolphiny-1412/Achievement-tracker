"""Declarative Layer 1 achievement rules and pure evaluation (operation (b)).

Why this design:

* **Declarative JSON only.** Rules are validated against a closed set of
  condition types and fields. There is no ``eval``, no expression parser, and
  no user Python execution, so loading a rule pack from another person cannot
  run code on your machine.
* **Pure evaluation.** :func:`evaluate_rules` takes plain data (rules +
  :class:`SessionFact` records) and returns :class:`RuleMatch` results without
  touching SQLite or reading the wall clock. Keeping detection (operation (b))
  separate from recording (operation (d), in :mod:`unlocks`) makes rules easy
  to test and safe to re-run.
* **Observed time only.** Each :class:`SessionFact` uses ``stop_at``
  (``ended_at`` when closed, otherwise ``last_seen_at``), matching how
  :func:`sessions.playtime_seconds` measures playtime.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .timeutil import truncate_ms

SUPPORTED_SCHEMA_VERSION = 1
DEFAULT_RULES_PATH = Path(__file__).parent / "rulesets" / "default_rules.json"
VALID_SCOPES = frozenset({"per_game", "global"})
_TOP_LEVEL_KEYS = frozenset({"schema_version", "rules"})
_RULE_KEYS = frozenset({"key", "title", "description", "scope", "condition"})


class RuleValidationError(ValueError):
    """A JSON rule file or rule definition is malformed or unsupported."""


# -- Condition models (closed set; no dynamic code) ---------------------------


@dataclass(frozen=True)
class FirstLaunchCondition:
    pass


@dataclass(frozen=True)
class TotalPlaytimeCondition:
    min_seconds: float


@dataclass(frozen=True)
class SessionCountCondition:
    min_sessions: int
    min_session_seconds: float = 0.0


@dataclass(frozen=True)
class DailyStreakCondition:
    min_days: int


Condition = (
    FirstLaunchCondition
    | TotalPlaytimeCondition
    | SessionCountCondition
    | DailyStreakCondition
)


@dataclass(frozen=True)
class Rule:
    key: str
    title: str
    description: str | None
    scope: str  # "per_game" | "global"
    condition: Condition


@dataclass(frozen=True)
class SessionFact:
    """One session reduced to the immutable facts rules may inspect."""

    session_id: int
    game_id: int
    started_at: datetime
    stop_at: datetime
    end_reason: str | None = None

    @property
    def duration_seconds(self) -> float:
        return max(0.0, (self.stop_at - self.started_at).total_seconds())


@dataclass(frozen=True)
class RuleMatch:
    """A rule satisfied by the supplied session facts (not yet recorded)."""

    rule: Rule
    game_id: int | None  # None for global rules
    unlocked_at: datetime
    evidence: dict[str, Any]


@dataclass(frozen=True)
class RuleProgress:
    """Current progress of one rule for a game (or global scope)."""

    rule: Rule
    game_id: int | None
    current: float
    target: float
    unit: str  # "launches" | "seconds" | "sessions" | "days"
    satisfied: bool

    @property
    def fraction(self) -> float:
        if self.target <= 0:
            return 1.0 if self.satisfied else 0.0
        return min(1.0, max(0.0, self.current / self.target))


# -- Parsing & strict validation ----------------------------------------------


def _require_non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RuleValidationError(f"{field} must be a non-empty string")
    return value.strip()


def _require_positive_number(value: Any, field: str) -> float:
    # In Python isinstance(True, int) is True; reject booleans explicitly.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleValidationError(f"{field} must be a number")
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        raise RuleValidationError(f"{field} must be a finite number > 0")
    return num


def _require_non_negative_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleValidationError(f"{field} must be a number")
    num = float(value)
    if not math.isfinite(num) or num < 0:
        raise RuleValidationError(f"{field} must be a finite number >= 0")
    return num


def _require_positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise RuleValidationError(f"{field} must be an integer >= 1")
    return value


def _check_keys(obj: Mapping[str, Any], allowed: frozenset[str], context: str) -> None:
    extra = set(obj.keys()) - allowed
    if extra:
        raise RuleValidationError(f"unknown field(s) in {context}: {sorted(extra)}")


def _parse_condition(raw: Any, rule_key: str) -> Condition:
    if not isinstance(raw, Mapping):
        raise RuleValidationError(f"rule {rule_key!r}: condition must be an object")
    kind = raw.get("type")
    if kind == "first_launch":
        _check_keys(raw, frozenset({"type"}), f"rule {rule_key!r} condition")
        return FirstLaunchCondition()
    if kind == "total_playtime_seconds":
        _check_keys(raw, frozenset({"type", "min_seconds"}), f"rule {rule_key!r} condition")
        if "min_seconds" not in raw:
            raise RuleValidationError(f"rule {rule_key!r}: missing min_seconds")
        return TotalPlaytimeCondition(
            min_seconds=_require_positive_number(raw["min_seconds"], f"rule {rule_key!r}.min_seconds")
        )
    if kind == "session_count":
        _check_keys(
            raw,
            frozenset({"type", "min_sessions", "min_session_seconds"}),
            f"rule {rule_key!r} condition",
        )
        if "min_sessions" not in raw:
            raise RuleValidationError(f"rule {rule_key!r}: missing min_sessions")
        min_sessions = _require_positive_int(raw["min_sessions"], f"rule {rule_key!r}.min_sessions")
        min_sec = 0.0
        if "min_session_seconds" in raw:
            min_sec = _require_non_negative_number(
                raw["min_session_seconds"], f"rule {rule_key!r}.min_session_seconds"
            )
        return SessionCountCondition(min_sessions=min_sessions, min_session_seconds=min_sec)
    if kind == "daily_streak":
        _check_keys(raw, frozenset({"type", "min_days"}), f"rule {rule_key!r} condition")
        if "min_days" not in raw:
            raise RuleValidationError(f"rule {rule_key!r}: missing min_days")
        return DailyStreakCondition(
            min_days=_require_positive_int(raw["min_days"], f"rule {rule_key!r}.min_days")
        )
    raise RuleValidationError(f"rule {rule_key!r}: unsupported condition type {kind!r}")


def parse_rules(data: Any) -> list[Rule]:
    """Validate a decoded JSON rules document and return :class:`Rule` objects."""
    if not isinstance(data, Mapping):
        raise RuleValidationError("rules document must be a JSON object")
    _check_keys(data, _TOP_LEVEL_KEYS, "rules document")
    version = data.get("schema_version")
    if isinstance(version, bool) or version != SUPPORTED_SCHEMA_VERSION:
        raise RuleValidationError(
            f"unsupported schema_version {version!r} (expected {SUPPORTED_SCHEMA_VERSION})"
        )
    raw_rules = data.get("rules")
    if not isinstance(raw_rules, list):
        raise RuleValidationError("rules must be a list")

    rules: list[Rule] = []
    seen: set[tuple[str, str]] = set()
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, Mapping):
            raise RuleValidationError(f"rule at index {idx} must be an object")
        _check_keys(item, _RULE_KEYS, f"rule at index {idx}")
        key = _require_non_empty_str(item.get("key"), f"rules[{idx}].key")
        title = _require_non_empty_str(item.get("title"), f"rules[{idx}].title")
        desc = item.get("description")
        if desc is not None and not isinstance(desc, str):
            raise RuleValidationError(f"rule {key!r}: description must be a string or null")
        scope = item.get("scope", "per_game")
        if scope not in VALID_SCOPES:
            raise RuleValidationError(
                f"rule {key!r}: scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}"
            )
        if (scope, key) in seen:
            raise RuleValidationError(f"duplicate rule key {key!r} in scope {scope!r}")
        seen.add((scope, key))
        condition = _parse_condition(item.get("condition"), key)
        rules.append(
            Rule(
                key=key,
                title=title,
                description=desc.strip() if isinstance(desc, str) and desc.strip() else None,
                scope=scope,
                condition=condition,
            )
        )
    return rules


def parse_rules_json(text: str) -> list[Rule]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuleValidationError(f"invalid JSON: {exc}") from exc
    return parse_rules(data)


def load_rules_file(path: str | Path) -> list[Rule]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise RuleValidationError(f"could not read rules file {path}: {exc}") from exc
    return parse_rules_json(text)


def load_default_rules() -> list[Rule]:
    return load_rules_file(DEFAULT_RULES_PATH)


# -- Pure evaluation ----------------------------------------------------------


def _eval_first_launch(
    ordered: Sequence[SessionFact],
) -> tuple[datetime, dict[str, Any]] | None:
    if not ordered:
        return None
    first = ordered[0]
    return truncate_ms(first.started_at), {"session_id": first.session_id}


def _eval_total_playtime(
    ordered: Sequence[SessionFact], cond: TotalPlaytimeCondition
) -> tuple[datetime, dict[str, Any]] | None:
    accumulated = 0.0
    for s in ordered:
        dur = s.duration_seconds
        if accumulated + dur >= cond.min_seconds:
            remaining = max(0.0, cond.min_seconds - accumulated)
            crossed_at = truncate_ms(s.started_at + timedelta(seconds=remaining))
            # Never claim an unlock time after the session's observed stop time.
            unlocked_at = min(crossed_at, truncate_ms(s.stop_at))
            total = sum(x.duration_seconds for x in ordered)
            return unlocked_at, {
                "threshold_seconds": cond.min_seconds,
                "observed_total_seconds": round(total, 3),
                "crossing_session_id": s.session_id,
            }
        accumulated += dur
    return None


def _eval_session_count(
    ordered: Sequence[SessionFact], cond: SessionCountCondition
) -> tuple[datetime, dict[str, Any]] | None:
    qualifying = [s for s in ordered if s.duration_seconds >= cond.min_session_seconds]
    if len(qualifying) < cond.min_sessions:
        return None
    nth = qualifying[cond.min_sessions - 1]
    return truncate_ms(nth.started_at), {
        "required_sessions": cond.min_sessions,
        "qualifying_sessions": len(qualifying),
        "crossing_session_id": nth.session_id,
    }


def _session_utc_days(s: SessionFact) -> list[tuple[date, datetime]]:
    """Return ``(utc_day, first_observed_moment_on_that_day)`` for a session.

    A session that crosses UTC midnight counts toward both days, with the
    second day's moment anchored at 00:00:00Z.
    """
    start = truncate_ms(s.started_at.astimezone(timezone.utc))
    stop = truncate_ms(s.stop_at.astimezone(timezone.utc))
    if stop < start:
        stop = start
    days: list[tuple[date, datetime]] = [(start.date(), start)]
    cur = start.date() + timedelta(days=1)
    end_day = stop.date()
    while cur <= end_day:
        midnight = datetime(cur.year, cur.month, cur.day, tzinfo=timezone.utc)
        if stop > midnight:
            days.append((cur, midnight))
        cur += timedelta(days=1)
    return days


def _eval_daily_streak(
    ordered: Sequence[SessionFact], cond: DailyStreakCondition
) -> tuple[datetime, dict[str, Any]] | None:
    # Map each UTC day with activity to the earliest observed moment on that day.
    day_moment: dict[date, datetime] = {}
    for s in ordered:
        for d, moment in _session_utc_days(s):
            if d not in day_moment or moment < day_moment[d]:
                day_moment[d] = moment
    if len(day_moment) < cond.min_days:
        return None

    sorted_days = sorted(day_moment)
    run = 0
    prev: date | None = None
    for d in sorted_days:
        if prev is not None and d == prev + timedelta(days=1):
            run += 1
        else:
            run = 1
        prev = d
        if run >= cond.min_days:
            return day_moment[d], {
                "required_days": cond.min_days,
                "streak_end_utc_day": d.isoformat(),
            }
    return None


def _evaluate_condition(
    ordered: Sequence[SessionFact], cond: Condition
) -> tuple[datetime, dict[str, Any]] | None:
    if isinstance(cond, FirstLaunchCondition):
        return _eval_first_launch(ordered)
    if isinstance(cond, TotalPlaytimeCondition):
        return _eval_total_playtime(ordered, cond)
    if isinstance(cond, SessionCountCondition):
        return _eval_session_count(ordered, cond)
    if isinstance(cond, DailyStreakCondition):
        return _eval_daily_streak(ordered, cond)
    raise AssertionError(f"unhandled condition: {cond!r}")  # pragma: no cover


def _max_daily_streak(ordered: Sequence[SessionFact]) -> int:
    days: set[date] = set()
    for s in ordered:
        for d, _ in _session_utc_days(s):
            days.add(d)
    if not days:
        return 0
    best = 0
    run = 0
    prev: date | None = None
    for d in sorted(days):
        if prev is not None and d == prev + timedelta(days=1):
            run += 1
        else:
            run = 1
        prev = d
        if run > best:
            best = run
    return best


def _progress_for_condition(
    ordered: Sequence[SessionFact], cond: Condition
) -> tuple[float, float, str, bool]:
    if isinstance(cond, FirstLaunchCondition):
        count = 1.0 if ordered else 0.0
        return count, 1.0, "launches", bool(ordered)
    if isinstance(cond, TotalPlaytimeCondition):
        total = round(sum(s.duration_seconds for s in ordered), 3)
        return total, float(cond.min_seconds), "seconds", total >= cond.min_seconds
    if isinstance(cond, SessionCountCondition):
        qualifying = sum(1 for s in ordered if s.duration_seconds >= cond.min_session_seconds)
        return float(qualifying), float(cond.min_sessions), "sessions", qualifying >= cond.min_sessions
    if isinstance(cond, DailyStreakCondition):
        best = _max_daily_streak(ordered)
        return float(best), float(cond.min_days), "days", best >= cond.min_days
    raise AssertionError(f"unhandled condition: {cond!r}")  # pragma: no cover


def compute_rule_progress(
    rules: Sequence[Rule],
    sessions: Sequence[SessionFact],
    *,
    game_ids: Iterable[int] | None = None,
) -> list[RuleProgress]:
    """Pure computation of current progress toward every rule."""
    ordered_all = sorted(sessions, key=lambda s: (s.started_at, s.session_id))
    by_game: dict[int, list[SessionFact]] = {}
    for s in ordered_all:
        by_game.setdefault(s.game_id, []).append(s)

    target_games = sorted(set(by_game.keys()) | (set(game_ids) if game_ids is not None else set()))
    items: list[RuleProgress] = []
    for rule in rules:
        if rule.scope == "global":
            cur, tgt, unit, sat = _progress_for_condition(ordered_all, rule.condition)
            items.append(RuleProgress(rule, None, cur, tgt, unit, sat))
        else:
            for gid in target_games:
                cur, tgt, unit, sat = _progress_for_condition(by_game.get(gid, ()), rule.condition)
                items.append(RuleProgress(rule, gid, cur, tgt, unit, sat))
    return items


def evaluate_rules(
    rules: Sequence[Rule],
    sessions: Sequence[SessionFact],
    *,
    game_ids: Iterable[int] | None = None,
) -> list[RuleMatch]:
    """Pure evaluation of ``rules`` against ``sessions``.

    Returns every rule that is currently satisfied, deterministically ordered.
    Does not touch the database or check what is already unlocked.
    """
    ordered_all = sorted(sessions, key=lambda s: (s.started_at, s.session_id))
    by_game: dict[int, list[SessionFact]] = {}
    for s in ordered_all:
        by_game.setdefault(s.game_id, []).append(s)

    target_games = sorted(set(by_game.keys()) | (set(game_ids) if game_ids is not None else set()))
    matches: list[RuleMatch] = []

    for rule in rules:
        if rule.scope == "global":
            hit = _evaluate_condition(ordered_all, rule.condition)
            if hit is not None:
                unlocked_at, evidence = hit
                matches.append(RuleMatch(rule=rule, game_id=None, unlocked_at=unlocked_at, evidence=evidence))
        else:
            for gid in target_games:
                game_sessions = by_game.get(gid, ())
                hit = _evaluate_condition(game_sessions, rule.condition)
                if hit is not None:
                    unlocked_at, evidence = hit
                    matches.append(
                        RuleMatch(rule=rule, game_id=gid, unlocked_at=unlocked_at, evidence=evidence)
                    )
    return matches
