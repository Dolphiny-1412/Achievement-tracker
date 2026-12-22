"""Pure rarity-aware achievement XP, player rank & trophy level calculations.

Why a dedicated module:
* Keeps XP & level math deterministic, transparent, and completely separated
  from achievement detection and database writes.
* Rewards genuinely rare achievements: base XP comes from trophy grade
  (Platinum 300 / Gold 90 / Silver 30 / Bronze or ungraded 15) and scales up
  with global rarity % (Ultra Rare <5% = 3x / min 120 XP, Very Rare <15% = 2x /
  min 60 XP, Rare <35% = 1.5x / min 35 XP), plus a +250 XP Mastery Bonus for
  100% completing any game with >= 5 achievements.
* Breaks XP down by provenance (``platform_import``, ``emulator``,
  ``game_connector``, ``tracker_auto``, ``tracker_manual``) so official
  trophies and tracker-native milestones stay clearly distinguished.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .dedup import load_deduplicated_achievements

GRADE_POINTS: Mapping[str, int] = {
    "platinum": 300,
    "gold": 90,
    "silver": 30,
    "bronze": 15,
}
DEFAULT_UNGRADED_POINTS = 15
MASTERY_BONUS_XP = 250
MASTERY_MIN_ACHIEVEMENTS = 5

# Progressive level curve:
# Levels 1..9   : 150 XP per level (Level 10 at 1,350 XP)
# Levels 10..49 : 300 XP per level (Level 50 at 13,350 XP)
# Levels 50+    : 600 XP per level
_TIER1_SPAN = 9
_TIER1_STEP = 150
_TIER1_CAP = _TIER1_SPAN * _TIER1_STEP  # 1,350
_TIER2_SPAN = 40
_TIER2_STEP = 300
_TIER2_CAP = _TIER1_CAP + _TIER2_SPAN * _TIER2_STEP  # 13,350
_TIER3_STEP = 600

_RANK_TIERS: tuple[tuple[int, str], ...] = (
    (100, "Grandmaster"),
    (75, "Legend"),
    (50, "Vanguard"),
    (35, "Archivist"),
    (20, "Curator"),
    (10, "Hunter"),
    (5, "Tracker"),
    (1, "Explorer"),
)


@dataclass(frozen=True)
class UnlockScoreInput:
    source: str
    grade: str | None
    game_id: int | None = None
    rarity_percent: float | None = None
    verification_level: str | None = None
    grade_inferred: bool = False


def is_xp_eligible(source: str, verification_level: str | None = None) -> bool:
    """Self-reported / manual unlocks never award XP so players cannot cheese levels."""
    if source == "tracker_manual":
        return False
    if verification_level == "self_reported":
        return False
    return True


@dataclass(frozen=True)
class ProfileScore:
    level: int
    rank: str
    total_points: int
    xp_from_unlocks: int
    mastery_bonus_xp: int
    completed_games: int
    points_into_level: int
    points_for_next_level: int
    level_progress: float
    total_unlocks: int
    points_by_source: Mapping[str, int]
    counts_by_grade: Mapping[str, int]
    points_by_game: Mapping[int, int]

    @property
    def total_xp(self) -> int:
        return self.total_points

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "rank": self.rank,
            "total_xp": self.total_points,
            "total_points": self.total_points,
            "xp_from_unlocks": self.xp_from_unlocks,
            "mastery_bonus_xp": self.mastery_bonus_xp,
            "completed_games": self.completed_games,
            "xp_into_level": self.points_into_level,
            "xp_for_next_level": self.points_for_next_level,
            "points_into_level": self.points_into_level,
            "points_for_next_level": self.points_for_next_level,
            "level_progress": round(self.level_progress, 4),
            "total_unlocks": self.total_unlocks,
            "xp_by_source": dict(self.points_by_source),
            "points_by_source": dict(self.points_by_source),
            "counts_by_grade": dict(self.counts_by_grade),
        }


def rank_for_level(level: int) -> str:
    lvl = max(1, int(level))
    for threshold, name in _RANK_TIERS:
        if lvl >= threshold:
            return name
    return "Explorer"


def grade_from_rarity(rarity_percent: float | None) -> str | None:
    """Derive a trophy grade from global unlock % when a platform has no native grades (e.g. Steam).

    Cutoffs:
    * ``< 10.0%`` -> ``gold`` (matches Steam's Rare threshold)
    * ``< 35.0%`` -> ``silver``
    * ``>= 35.0%`` -> ``bronze``
    """
    if rarity_percent is None:
        return None
    pct = float(rarity_percent)
    if pct < 10.0:
        return "gold"
    if pct < 35.0:
        return "silver"
    return "bronze"


def effective_grade(grade: str | None, rarity_percent: float | None = None) -> tuple[str | None, bool]:
    """Return ``(grade, is_inferred)``. Official grades always take precedence over rarity."""
    if grade and grade.strip().lower() in GRADE_POINTS:
        return grade.strip().lower(), False
    derived = grade_from_rarity(rarity_percent)
    if derived is not None:
        return derived, True
    return None, False


def points_for_grade(grade: str | None) -> int:
    if not grade:
        return DEFAULT_UNGRADED_POINTS
    return GRADE_POINTS.get(grade.strip().lower(), DEFAULT_UNGRADED_POINTS)


def xp_for_achievement(grade: str | None, rarity_percent: float | None = None) -> int:
    """Compute XP for one achievement using trophy grade and optional global rarity %."""
    base = points_for_grade(grade)
    if rarity_percent is None:
        return base
    pct = float(rarity_percent)
    if pct < 5.0:
        return max(120, int(round(base * 3.0)))
    if pct < 15.0:
        return max(60, int(round(base * 2.0)))
    if pct < 35.0:
        return max(35, int(round(base * 1.5)))
    return base


def level_from_points(total_points: int) -> tuple[int, int, int]:
    """Return ``(level, xp_into_level, xp_needed_for_next_level)``."""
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
    completed_game_ids: Sequence[int] = (),
) -> ProfileScore:
    """Pure XP, rank, and level computation over unlock records."""
    allowed = set(sources) if sources is not None else None
    xp_from_unlocks = 0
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
        xp_grade = None if u.grade_inferred else u.grade
        pts = (
            xp_for_achievement(xp_grade, u.rarity_percent)
            if is_xp_eligible(u.source, u.verification_level)
            else 0
        )
        xp_from_unlocks += pts
        total_unlocks += 1
        by_source[u.source] = by_source.get(u.source, 0) + pts
        g = u.grade.strip().lower() if u.grade else ""
        if g in ("platinum", "gold", "silver", "bronze"):
            by_grade[g] += 1
        else:
            by_grade["ungraded"] += 1
        if u.game_id is not None:
            by_game[u.game_id] = by_game.get(u.game_id, 0) + pts

    unique_completed = sorted(set(completed_game_ids))
    mastery_bonus = len(unique_completed) * MASTERY_BONUS_XP
    for gid in unique_completed:
        by_game[gid] = by_game.get(gid, 0) + MASTERY_BONUS_XP

    total_xp = xp_from_unlocks + mastery_bonus
    level, into, step = level_from_points(total_xp)
    return ProfileScore(
        level=level,
        rank=rank_for_level(level),
        total_points=total_xp,
        xp_from_unlocks=xp_from_unlocks,
        mastery_bonus_xp=mastery_bonus,
        completed_games=len(unique_completed),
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
    """Query deduplicated unlocks from SQLite (excluding non-game apps & hidden games) and compute :class:`ProfileScore`."""
    excluded_ids = {
        int(r[0]) for r in conn.execute("SELECT id FROM games WHERE category = 'app' OR hidden = 1")
    }
    deduped = [r for r in load_deduplicated_achievements(conn) if r.get("game_id") not in excluded_ids]
    allowed = set(sources) if sources is not None else None

    # Count per-game official/emulator completion for the 100% Mastery Bonus.
    game_totals: dict[int, int] = {}
    game_unlocked: dict[int, int] = {}
    inputs: list[UnlockScoreInput] = []

    for r in deduped:
        src = str(r["source"])
        gid = int(r["game_id"]) if r.get("game_id") is not None else None
        vlevel = str(r["verification_level"]) if r.get("verification_level") else None
        eligible = is_xp_eligible(src, vlevel)
        if allowed is None or src in allowed:
            if gid is not None and src in ("platform_import", "emulator", "game_connector"):
                game_totals[gid] = game_totals.get(gid, 0) + 1
                if r["unlocked"] and eligible:
                    game_unlocked[gid] = game_unlocked.get(gid, 0) + 1
        if r["unlocked"]:
            inputs.append(
                UnlockScoreInput(
                    source=src,
                    grade=str(r["grade"]) if r.get("grade") else None,
                    game_id=gid,
                    rarity_percent=float(r["rarity_percent"]) if r.get("rarity_percent") is not None else None,
                    verification_level=vlevel,
                    grade_inferred=bool(r.get("grade_inferred")),
                )
            )

    completed_ids = [
        gid
        for gid, total in game_totals.items()
        if total >= MASTERY_MIN_ACHIEVEMENTS and game_unlocked.get(gid, 0) >= total
    ]
    return compute_profile_score(inputs, sources=sources, completed_game_ids=completed_ids)
