"""Pure achievement scoring & trophy level calculations.

Why a dedicated module:
* Keeps scoring deterministic, transparent, and completely separated from
  achievement detection and database writes.
* Breaks points down by provenance (``platform_import``, ``emulator``,
  ``game_connector``, ``tracker_auto``, ``tracker_manual``) so official
  platform trophies and tracker-native milestones are never conflated.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

GRADE_POINTS: Mapping[str, int] = {
    "platinum": 300,
    "gold": 90,
    "silver": 30,
    "bronze": 15,
}
DEFAULT_UNGRADED_POINTS = 15

# Progressive level curve (PSN-inspired, smooth at small and large libraries):
# Levels 1..9   : 150 pts per level (level 10 at 1,350 pts)
# Levels 10..49 : 300 pts per level (level 50 at 13,350 pts)
# Levels 50+    : 600 pts per level
_TIER1_SPAN = 9
_TIER1_STEP = 150
_TIER1_CAP = _TIER1_SPAN * _TIER1_STEP  # 1,350
_TIER2_SPAN = 40
_TIER2_STEP = 300
_TIER2_CAP = _TIER1_CAP + _TIER2_SPAN * _TIER2_STEP  # 13,350
_TIER3_STEP = 600


@dataclass(frozen=True)
class UnlockScoreInput:
    source: str
    grade: str | None
    game_id: int | None = None


@dataclass(frozen=True)
class ProfileScore:
    level: int
    total_points: int
    points_into_level: int
    points_for_next_level: int
    level_progress: float
    total_unlocks: int
    points_by_source: Mapping[str, int]
    counts_by_grade: Mapping[str, int]
    points_by_game: Mapping[int, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "total_points": self.total_points,
            "points_into_level": self.points_into_level,
            "points_for_next_level": self.points_for_next_level,
            "level_progress": round(self.level_progress, 4),
            "total_unlocks": self.total_unlocks,
            "points_by_source": dict(self.points_by_source),
            "counts_by_grade": dict(self.counts_by_grade),
        }


def points_for_grade(grade: str | None) -> int:
    if not grade:
        return DEFAULT_UNGRADED_POINTS
    return GRADE_POINTS.get(grade.strip().lower(), DEFAULT_UNGRADED_POINTS)


def level_from_points(total_points: int) -> tuple[int, int, int]:
    """Return ``(level, points_into_level, points_needed_for_next_level)``."""
    pts = max(0, int(total_points))
    if pts < _TIER1_CAP:
        lvl = 1 + (pts // _TIER1_STEP)
        into = pts % _TIER1_STEP
        return lvl, into, _TIER1_STEP
    if pts < _TIER2_CAP:
        rem = pts - _TIER1_CAP
        lvl = 1 + _TIER1_SPAN + (rem // _TIER2_STEP)
        into = rem % _TIER2_STEP
        return lvl, into, _TIER2_STEP
    rem = pts - _TIER2_CAP
    lvl = 1 + _TIER1_SPAN + _TIER2_SPAN + (rem // _TIER3_STEP)
    into = rem % _TIER3_STEP
    return lvl, into, _TIER3_STEP


def compute_profile_score(
    unlocks: Sequence[UnlockScoreInput],
    *,
    sources: Sequence[str] | None = None,
) -> ProfileScore:
    """Pure score & level computation over unlock records."""
    allowed = set(sources) if sources is not None else None
    total_points = 0
    total_unlocks = 0
    by_source: dict[str, int] = {}
    by_grade: dict[str, int] = {
        "platinum": 0,
        "gold": 0,
        "silver": 0,
        "bronze": 0,
        "ungraded": 0,
    }
    by_game: dict[int, int] = {}

    for u in unlocks:
        if allowed is not None and u.source not in allowed:
            continue
        pts = points_for_grade(u.grade)
        total_points += pts
        total_unlocks += 1
        by_source[u.source] = by_source.get(u.source, 0) + pts
        g = u.grade.strip().lower() if u.grade else ""
        if g in ("platinum", "gold", "silver", "bronze"):
            by_grade[g] += 1
        else:
            by_grade["ungraded"] += 1
        if u.game_id is not None:
            by_game[u.game_id] = by_game.get(u.game_id, 0) + pts

    level, into, step = level_from_points(total_points)
    return ProfileScore(
        level=level,
        total_points=total_points,
        points_into_level=into,
        points_for_next_level=step,
        level_progress=(into / step) if step else 0.0,
        total_unlocks=total_unlocks,
        points_by_source=by_source,
        counts_by_grade=by_grade,
        points_by_game=by_game,
    )


def load_profile_score(
    conn: sqlite3.Connection, *, sources: Sequence[str] | None = None
) -> ProfileScore:
    """Query unlocks from SQLite and compute :class:`ProfileScore`."""
    rows = conn.execute(
        """
        SELECT a.game_id, a.source, a.grade
        FROM achievement_unlocks u
        JOIN achievements a ON a.id = u.achievement_id
        """
    ).fetchall()
    inputs = [
        UnlockScoreInput(
            source=str(r["source"]),
            grade=str(r["grade"]) if r["grade"] else None,
            game_id=int(r["game_id"]) if r["game_id"] is not None else None,
        )
        for r in rows
    ]
    return compute_profile_score(inputs, sources=sources)
