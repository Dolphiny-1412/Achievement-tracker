"""Progressive spoiler-free achievement hints and portable local hint packs.

Design principles:
* **Opt-in progressive reveal:** hints are split into 3 explicit tiers:
  - Tier 1: Gentle Nudge (zero spoilers — general area, timing, or category)
  - Tier 2: Specific Direction (minimal spoilers — mechanic or trigger clue)
  - Tier 3: Exact Requirement (full clear condition, only shown on request)
* **Zero accidental leakage:** :func:`get_achievement_hints` returns *only*
  hints with ``tier <= max_tier`` while reporting ``available_tiers`` so UIs
  can offer a "Reveal next hint" button without transmitting deeper text early.
* **100% offline & portable:** hints live inside SQLite and can be imported or
  exported as plain JSON hint packs (``schema_version: 1``) with strict validation.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .db import transaction
from .registry import find_game_loose
from .rules import compute_rule_progress, load_default_rules
from .timeutil import Clock, to_iso, utc_now
from .unlocks import load_session_facts

HINT_PACK_SCHEMA_VERSION = 1
MAX_HINT_LENGTH = 1000
MAX_HINT_PACK_BYTES = 1 * 1024 * 1024
VALID_TIERS = (1, 2, 3)
VALID_HINT_SOURCES = frozenset({"user", "community_pack", "builtin"})
VALID_HINT_TAGS = frozenset(
    {
        "missable",
        "post_game_ok",
        "exploration",
        "combat",
        "collection",
        "story",
        "multi_playthrough",
        "co_op",
        "difficulty",
        "time_based",
    }
)
TIER_LABELS: dict[int, str] = {
    1: "Gentle Nudge (Zero Spoilers)",
    2: "Specific Direction (Minimal Spoilers)",
    3: "Exact Requirement",
}


class HintError(ValueError):
    """Invalid hint payload, tier, tag, or hint pack."""


class UnknownAchievementError(LookupError):
    """Referenced achievement ID does not exist."""


@dataclass(frozen=True)
class HintEntry:
    tier: int
    label: str
    text: str
    source: str
    updated_at: str | None = None


@dataclass(frozen=True)
class AchievementHintsView:
    achievement_id: int
    key: str
    is_hidden: bool
    unlocked: bool
    missable: bool
    hint_tags: tuple[str, ...]
    available_tiers: tuple[int, ...]
    revealed_max_tier: int
    hints: tuple[HintEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "achievement_id": self.achievement_id,
            "key": self.key,
            "is_hidden": self.is_hidden,
            "unlocked": self.unlocked,
            "missable": self.missable,
            "hint_tags": list(self.hint_tags),
            "available_tiers": list(self.available_tiers),
            "revealed_max_tier": self.revealed_max_tier,
            "hints": [
                {
                    "tier": h.tier,
                    "label": h.label,
                    "text": h.text,
                    "source": h.source,
                    "updated_at": h.updated_at,
                }
                for h in self.hints
            ],
        }


@dataclass(frozen=True)
class HintPackImportSummary:
    game_id: int
    game_name: str
    achievements_matched: int
    achievements_unmatched: int
    hints_written: int


def _normalize_tags(raw_tags: Sequence[str] | None) -> list[str]:
    if raw_tags is None:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for t in raw_tags:
        if not isinstance(t, str):
            raise HintError("hint tags must be strings")
        clean = t.strip().lower().replace(" ", "_").replace("-", "_")
        if not clean:
            continue
        if clean not in VALID_HINT_TAGS:
            raise HintError(f"unsupported hint tag {t!r}; allowed: {sorted(VALID_HINT_TAGS)}")
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _parse_stored_tags(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if not isinstance(loaded, list):
        return ()
    return tuple(str(x) for x in loaded if isinstance(x, str))


def set_achievement_hint(
    conn: sqlite3.Connection,
    achievement_id: int,
    *,
    tier: int,
    hint_text: str,
    source: str = "user",
    clock: Clock = utc_now,
) -> HintEntry:
    """Create or update one progressive hint tier (1, 2, or 3) for an achievement."""
    if isinstance(tier, bool) or tier not in VALID_TIERS:
        raise HintError(f"hint tier must be 1, 2, or 3 (got {tier!r})")
    if source not in VALID_HINT_SOURCES:
        raise HintError(f"invalid hint source {source!r}")
    clean = hint_text.strip() if isinstance(hint_text, str) else ""
    if not clean:
        raise HintError("hint text must not be empty")
    if len(clean) > MAX_HINT_LENGTH:
        raise HintError(f"hint text exceeds {MAX_HINT_LENGTH} characters")

    exists = conn.execute(
        "SELECT 1 FROM achievements WHERE id = ?", (achievement_id,)
    ).fetchone()
    if exists is None:
        raise UnknownAchievementError(f"no achievement with id {achievement_id}")

    now_iso = to_iso(clock())
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO achievement_hints (achievement_id, tier, hint_text, source, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (achievement_id, tier) DO UPDATE
            SET hint_text = excluded.hint_text,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (achievement_id, tier, clean, source, now_iso),
        )
    return HintEntry(
        tier=tier,
        label=TIER_LABELS[tier],
        text=clean,
        source=source,
        updated_at=now_iso,
    )


def set_achievement_spoiler_meta(
    conn: sqlite3.Connection,
    achievement_id: int,
    *,
    is_hidden: bool | None = None,
    missable: bool | None = None,
    hint_tags: Sequence[str] | None = None,
) -> None:
    """Update spoiler-safe metadata (hidden, missable, tags) without altering unlocks."""
    row = conn.execute(
        "SELECT is_hidden, missable, hint_tags FROM achievements WHERE id = ?",
        (achievement_id,),
    ).fetchone()
    if row is None:
        raise UnknownAchievementError(f"no achievement with id {achievement_id}")

    new_hidden = int(row["is_hidden"]) if is_hidden is None else (1 if is_hidden else 0)
    new_missable = int(row["missable"]) if missable is None else (1 if missable else 0)
    if hint_tags is None:
        new_tags_json = row["hint_tags"] or "[]"
    else:
        norm = _normalize_tags(hint_tags)
        if new_missable and "missable" not in norm:
            norm.insert(0, "missable")
        new_tags_json = json.dumps(norm, separators=(",", ":"))

    with transaction(conn):
        conn.execute(
            """
            UPDATE achievements
            SET is_hidden = ?, missable = ?, hint_tags = ?
            WHERE id = ?
            """,
            (new_hidden, new_missable, new_tags_json, achievement_id),
        )


def _builtin_tracker_auto_hints(
    conn: sqlite3.Connection,
    *,
    game_id: int | None,
    key: str,
) -> dict[int, HintEntry]:
    """Generate helpful zero-spoiler progress hints for built-in Layer 1 rules."""
    rules = {r.key: r for r in load_default_rules()}
    rule = rules.get(key)
    if rule is None:
        return {}
    facts = load_session_facts(conn)
    progs = compute_rule_progress([rule], facts, game_ids=[game_id] if game_id is not None else [])
    target_prog = next((p for p in progs if p.game_id == game_id), None)

    tier1_text = (
        "Automatic local playtime/session milestone — tracks automatically while you play; never missable."
    )
    if target_prog is None:
        tier2_text = rule.description or f"Meet the {rule.title} milestone while tracking sessions."
    elif target_prog.satisfied:
        tier2_text = f"Requirement already satisfied ({target_prog.current}/{target_prog.target} {target_prog.unit})."
    else:
        remaining = max(0, int(target_prog.target - target_prog.current))
        pct = target_prog.fraction * 100.0
        if target_prog.unit == "seconds":
            hrs = remaining // 3600
            mins = (remaining % 3600) // 60
            tier2_text = (
                f"Play about {hrs}h {mins}m more ({pct:.0f}% complete)."
            )
        else:
            tier2_text = (
                f"{remaining} more {target_prog.unit} needed "
                f"({target_prog.current}/{target_prog.target}, {pct:.0f}% complete)."
            )

    return {
        1: HintEntry(tier=1, label=TIER_LABELS[1], text=tier1_text, source="builtin"),
        2: HintEntry(tier=2, label=TIER_LABELS[2], text=tier2_text, source="builtin"),
    }


def get_achievement_hints(
    conn: sqlite3.Connection,
    achievement_id: int,
    *,
    max_tier: int = 1,
    include_builtin: bool = True,
) -> AchievementHintsView:
    """Return spoiler-safe metadata and ONLY hints with ``tier <= max_tier``."""
    if isinstance(max_tier, bool) or not (0 <= max_tier <= 3):
        raise HintError("max_tier must be between 0 and 3")

    row = conn.execute(
        """
        SELECT a.id, a.game_id, a.key, a.source, a.is_hidden, a.missable, a.hint_tags,
               u.unlocked_at
        FROM achievements a
        LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
        WHERE a.id = ?
        """,
        (achievement_id,),
    ).fetchone()
    if row is None:
        raise UnknownAchievementError(f"no achievement with id {achievement_id}")

    by_tier: dict[int, HintEntry] = {}
    if include_builtin and row["source"] == "tracker_auto":
        by_tier.update(
            _builtin_tracker_auto_hints(
                conn,
                game_id=int(row["game_id"]) if row["game_id"] is not None else None,
                key=str(row["key"]),
            )
        )

    for hrow in conn.execute(
        """
        SELECT tier, hint_text, source, updated_at
        FROM achievement_hints
        WHERE achievement_id = ?
        ORDER BY tier
        """,
        (achievement_id,),
    ):
        t = int(hrow["tier"])
        by_tier[t] = HintEntry(
            tier=t,
            label=TIER_LABELS[t],
            text=str(hrow["hint_text"]),
            source=str(hrow["source"]),
            updated_at=hrow["updated_at"],
        )

    available = tuple(sorted(by_tier.keys()))
    revealed = tuple(by_tier[t] for t in available if t <= max_tier)
    return AchievementHintsView(
        achievement_id=int(row["id"]),
        key=str(row["key"]),
        is_hidden=bool(row["is_hidden"]),
        unlocked=row["unlocked_at"] is not None,
        missable=bool(row["missable"]),
        hint_tags=_parse_stored_tags(row["hint_tags"]),
        available_tiers=available,
        revealed_max_tier=max_tier,
        hints=revealed,
    )


def available_hint_tiers_by_achievement(
    conn: sqlite3.Connection, achievement_ids: Sequence[int]
) -> dict[int, list[int]]:
    """Batch-fetch available stored hint tiers for a set of achievement IDs."""
    if not achievement_ids:
        return {}
    placeholders = ",".join("?" for _ in achievement_ids)
    out: dict[int, list[int]] = {}
    for row in conn.execute(
        f"""
        SELECT achievement_id, tier
        FROM achievement_hints
        WHERE achievement_id IN ({placeholders})
        ORDER BY achievement_id, tier
        """,
        tuple(achievement_ids),
    ):
        out.setdefault(int(row["achievement_id"]), []).append(int(row["tier"]))
    return out


def import_hint_pack(
    conn: sqlite3.Connection,
    pack_data: Mapping[str, Any],
    *,
    clock: Clock = utc_now,
) -> HintPackImportSummary:
    """Validate and import a portable spoiler-free hint pack JSON object."""
    if not isinstance(pack_data, Mapping):
        raise HintError("hint pack must be a JSON object")
    ver = pack_data.get("schema_version")
    if isinstance(ver, bool) or ver != HINT_PACK_SCHEMA_VERSION:
        raise HintError(f"unsupported hint pack schema_version {ver!r}")
    raw_game = str(pack_data.get("game") or "").strip()
    if not raw_game:
        raise HintError("hint pack requires a non-empty 'game' name")
    game = find_game_loose(conn, raw_game)
    if game is None:
        raise HintError(f"game {raw_game!r} is not registered in this tracker")

    entries = pack_data.get("achievements")
    if not isinstance(entries, list) or not entries:
        raise HintError("hint pack must include a non-empty 'achievements' list")

    # Pre-index achievements for this game by key and casefolded title.
    by_key: dict[str, int] = {}
    by_title: dict[str, int] = {}
    for row in conn.execute(
        "SELECT id, key, title FROM achievements WHERE game_id = ?", (game.id,)
    ):
        by_key[str(row["key"]).casefold()] = int(row["id"])
        by_title[str(row["title"]).casefold()] = int(row["id"])

    # Validate all entries up front before touching SQLite.
    validated: list[tuple[int | None, bool | None, bool | None, list[str] | None, dict[int, str]]] = []
    for item in entries:
        if not isinstance(item, Mapping):
            raise HintError("each entry in 'achievements' must be an object")
        key = str(item.get("key") or "").strip()
        title = str(item.get("title") or "").strip()
        if not key and not title:
            raise HintError("each hint entry must specify 'key' or 'title'")
        aid = by_key.get(key.casefold()) if key else None
        if aid is None and title:
            aid = by_title.get(title.casefold())

        missable = item.get("missable")
        if missable is not None and not isinstance(missable, bool):
            raise HintError("entry 'missable' must be a boolean")
        is_hidden = item.get("is_hidden")
        if is_hidden is not None and not isinstance(is_hidden, bool):
            raise HintError("entry 'is_hidden' must be a boolean")
        raw_tags = item.get("tags")
        tags = _normalize_tags(raw_tags) if raw_tags is not None else None

        raw_hints = item.get("hints") or {}
        if not isinstance(raw_hints, Mapping):
            raise HintError("entry 'hints' must be an object mapping tier '1'/'2'/'3' to text")
        tiers: dict[int, str] = {}
        for k, v in raw_hints.items():
            if str(k) not in ("1", "2", "3"):
                raise HintError(f"invalid hint tier key {k!r}; expected '1', '2', or '3'")
            if not isinstance(v, str) or not v.strip():
                raise HintError(f"tier {k} hint must be a non-empty string")
            if len(v.strip()) > MAX_HINT_LENGTH:
                raise HintError(f"tier {k} hint exceeds {MAX_HINT_LENGTH} characters")
            tiers[int(k)] = v.strip()

        validated.append((aid, is_hidden, missable, tags, tiers))

    now_iso = to_iso(clock())
    matched = 0
    unmatched = 0
    hints_written = 0
    with transaction(conn):
        for aid, is_hidden, missable, tags, tiers in validated:
            if aid is None:
                unmatched += 1
                continue
            matched += 1
            if is_hidden is not None or missable is not None or tags is not None:
                cur_row = conn.execute(
                    "SELECT is_hidden, missable, hint_tags FROM achievements WHERE id = ?",
                    (aid,),
                ).fetchone()
                new_h = int(cur_row["is_hidden"]) if is_hidden is None else (1 if is_hidden else 0)
                new_m = int(cur_row["missable"]) if missable is None else (1 if missable else 0)
                if tags is None:
                    new_t = cur_row["hint_tags"] or "[]"
                else:
                    merged_tags = list(tags)
                    if new_m and "missable" not in merged_tags:
                        merged_tags.insert(0, "missable")
                    new_t = json.dumps(merged_tags, separators=(",", ":"))
                conn.execute(
                    "UPDATE achievements SET is_hidden = ?, missable = ?, hint_tags = ? WHERE id = ?",
                    (new_h, new_m, new_t, aid),
                )
            for t_num, text in tiers.items():
                conn.execute(
                    """
                    INSERT INTO achievement_hints (achievement_id, tier, hint_text, source, updated_at)
                    VALUES (?, ?, ?, 'community_pack', ?)
                    ON CONFLICT (achievement_id, tier) DO UPDATE
                    SET hint_text = excluded.hint_text,
                        source = excluded.source,
                        updated_at = excluded.updated_at
                    """,
                    (aid, t_num, text, now_iso),
                )
                hints_written += 1

    return HintPackImportSummary(
        game_id=game.id,
        game_name=game.name,
        achievements_matched=matched,
        achievements_unmatched=unmatched,
        hints_written=hints_written,
    )


def load_and_import_hint_pack(
    conn: sqlite3.Connection, path: str | Path, *, clock: Clock = utc_now
) -> HintPackImportSummary:
    target = Path(path)
    if not target.is_file():
        raise HintError(f"hint pack file not found: {target}")
    if target.stat().st_size > MAX_HINT_PACK_BYTES:
        raise HintError(f"hint pack exceeds {MAX_HINT_PACK_BYTES} bytes")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HintError(f"could not read hint pack {target}: {exc}") from exc
    return import_hint_pack(conn, data, clock=clock)


def export_hint_pack(conn: sqlite3.Connection, game_id: int) -> dict[str, Any]:
    """Export all stored spoiler-free hints for one game as a portable JSON pack."""
    grow = conn.execute("SELECT id, name FROM games WHERE id = ?", (game_id,)).fetchone()
    if grow is None:
        raise HintError(f"no game with id {game_id}")

    ach_rows = conn.execute(
        """
        SELECT id, key, title, is_hidden, missable, hint_tags
        FROM achievements
        WHERE game_id = ?
        ORDER BY id
        """,
        (game_id,),
    ).fetchall()
    exported: list[dict[str, Any]] = []
    for a in ach_rows:
        aid = int(a["id"])
        hrows = conn.execute(
            "SELECT tier, hint_text FROM achievement_hints WHERE achievement_id = ? ORDER BY tier",
            (aid,),
        ).fetchall()
        tags = list(_parse_stored_tags(a["hint_tags"]))
        if not hrows and not a["missable"] and not tags:
            continue
        exported.append(
            {
                "key": str(a["key"]),
                "title": str(a["title"]),
                "is_hidden": bool(a["is_hidden"]),
                "missable": bool(a["missable"]),
                "tags": tags,
                "hints": {str(r["tier"]): str(r["hint_text"]) for r in hrows},
            }
        )
    return {
        "schema_version": HINT_PACK_SCHEMA_VERSION,
        "game": str(grow["name"]),
        "achievements": exported,
    }
