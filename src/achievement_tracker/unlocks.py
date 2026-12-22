"""Recording and querying rule-derived achievement unlocks (operation (d)).

Kept separate from :mod:`rules` (operation (b): pure achievement detection):

* :func:`evaluate_database` opens one transaction, reads session facts,
  calls the pure :func:`rules.evaluate_rules`, and records any new unlocks.
* Every rule-derived achievement keeps ``source = 'tracker_auto'`` and every
  unlock keeps ``verification_level = 'rule_derived'`` and
  ``origin = 'rules_engine'``.
* Idempotency is enforced by the database itself: ``achievement_unlocks`` has
  ``achievement_id`` as its primary key (``ON CONFLICT DO NOTHING``), and
  ``achievement_events`` deduplicates on ``idempotency_key``. Evaluating
  twice is always harmless.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Sequence

from .db import transaction
from .events import record_event
from .plugins import ImportedAchievement
from .registry import find_game
from .rules import Rule, RuleMatch, SessionFact, evaluate_rules, load_default_rules
from .timeutil import Clock, from_iso, to_iso, utc_now
from .verification import VerifiedConnectorEvent

RULE_SOURCE = "tracker_auto"
RULE_VERIFICATION_LEVEL = "rule_derived"
RULE_ORIGIN = "rules_engine"

CONNECTOR_SOURCE = "game_connector"
CONNECTOR_VERIFICATION_LEVEL = "connector_reported"
CONNECTOR_ORIGIN = "connector"

MANUAL_SOURCE = "tracker_manual"
MANUAL_VERIFICATION_LEVEL = "self_reported"
MANUAL_ORIGIN = "manual"


class UnknownGameError(LookupError):
    """Connector referenced a game that is not registered in the tracker."""


@dataclass(frozen=True)
class ConnectorRecordResult:
    event_id: int
    created: bool
    unlocked: bool
    achievement_id: int | None = None


@dataclass(frozen=True)
class ImportRecordSummary:
    definitions_seen: int
    newly_unlocked: int
    already_unlocked: int


@dataclass(frozen=True)
class UnlockRecord:
    achievement_id: int
    game_id: int | None
    game_name: str | None
    key: str
    title: str
    description: str | None
    source: str
    verification_level: str
    origin: str
    unlocked_at: str
    recorded_at: str
    event_id: int | None
    platform: str | None = None
    grade: str | None = None
    icon_path: str | None = None
    icon_locked_path: str | None = None


def load_session_facts(conn: sqlite3.Connection) -> list[SessionFact]:
    """Read sessions as immutable facts using observed stop time only."""
    rows = conn.execute(
        """
        SELECT id, game_id, started_at, coalesce(ended_at, last_seen_at, started_at) AS stop_at,
               end_reason
        FROM sessions
        ORDER BY started_at, id
        """
    ).fetchall()
    return [
        SessionFact(
            session_id=int(r["id"]),
            game_id=int(r["game_id"]),
            started_at=from_iso(r["started_at"]),
            stop_at=from_iso(r["stop_at"]),
            end_reason=r["end_reason"],
        )
        for r in rows
    ]


def _clean_rarity(val: float | None) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = round(float(val), 2)
    except (TypeError, ValueError):
        return None
    if not (0.0 <= f <= 100.0):
        return None
    return f


def _ensure_achievement(
    conn: sqlite3.Connection,
    *,
    game_id: int | None,
    source: str,
    key: str,
    title: str,
    description: str | None,
    now_iso: str,
    platform: str | None = None,
    grade: str | None = None,
    icon_url: str | None = None,
    icon_locked_url: str | None = None,
    is_hidden: bool = False,
    rarity_percent: float | None = None,
) -> int:
    """Insert an achievement definition for ``(game_id, source, key)`` if missing.

    If it already exists, backfills any missing metadata (description, platform,
    grade, icon URLs, hidden flag, rarity percentage) without touching existing unlocks.
    """
    row = conn.execute(
        """
        SELECT id, description, platform, grade, icon_url, icon_locked_url, is_hidden, rarity_percent
        FROM achievements
        WHERE ifnull(game_id, 0) = ifnull(?, 0) AND source = ? AND key = ?
        """,
        (game_id, source, key),
    ).fetchone()
    hidden_int = 1 if is_hidden else 0
    clean_rarity = _clean_rarity(rarity_percent)
    if row is not None:
        aid = int(row["id"])
        new_desc = row["description"] or description
        new_plat = row["platform"] or platform
        new_grade = row["grade"] or grade
        new_icon = row["icon_url"] or icon_url
        new_locked = row["icon_locked_url"] or icon_locked_url
        new_hidden = 1 if (int(row["is_hidden"]) or hidden_int) else 0
        new_rarity = clean_rarity if clean_rarity is not None else row["rarity_percent"]
        if (
            new_desc != row["description"]
            or new_plat != row["platform"]
            or new_grade != row["grade"]
            or new_icon != row["icon_url"]
            or new_locked != row["icon_locked_url"]
            or new_hidden != int(row["is_hidden"])
            or new_rarity != row["rarity_percent"]
        ):
            conn.execute(
                """
                UPDATE achievements
                SET description = ?, platform = ?, grade = ?, icon_url = ?,
                    icon_locked_url = ?, is_hidden = ?, rarity_percent = ?
                WHERE id = ?
                """,
                (new_desc, new_plat, new_grade, new_icon, new_locked, new_hidden, new_rarity, aid),
            )
        return aid
    cur = conn.execute(
        """
        INSERT INTO achievements
            (game_id, key, title, description, source, platform, grade,
             icon_url, icon_locked_url, is_hidden, rarity_percent, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            game_id,
            key,
            title,
            description,
            source,
            platform,
            grade,
            icon_url,
            icon_locked_url,
            hidden_int,
            clean_rarity,
            now_iso,
        ),
    )
    return int(cur.lastrowid)


def _ensure_rule_achievement(
    conn: sqlite3.Connection, rule: Rule, game_id: int | None, now_iso: str
) -> int:
    """Insert the ``tracker_auto`` achievement definition if missing, returning its id."""
    return _ensure_achievement(
        conn,
        game_id=game_id,
        source=RULE_SOURCE,
        key=rule.key,
        title=rule.title,
        description=rule.description,
        now_iso=now_iso,
    )


def record_connector_event(
    conn: sqlite3.Connection,
    event: VerifiedConnectorEvent,
    *,
    clock: Clock = utc_now,
) -> ConnectorRecordResult:
    """Record a verified connector event (and optional unlock) transactionally.

    Connector unlocks are always tagged ``source = 'game_connector'``,
    ``verification_level = 'connector_reported'``, ``origin = 'connector'``
    and can only target already-registered games.
    """
    if event.event_type == "ping" or event.game is None or event.idempotency_key is None:
        raise ValueError("only verified custom_event or achievement_unlock events can be recorded")

    game = find_game(conn, event.game)
    if game is None:
        raise UnknownGameError(f"game {event.game!r} is not registered")

    now = clock()
    now_iso = to_iso(now)
    occurred = event.occurred_at or now
    stored_payload = dict(event.payload)
    if event.achievement_key is not None:
        stored_payload.setdefault("achievement_key", event.achievement_key)
    if event.title is not None:
        stored_payload.setdefault("title", event.title)

    with transaction(conn):
        event_id, created = record_event(
            conn,
            idempotency_key=f"connector:{event.connector_id}:{event.idempotency_key}",
            event_type=event.event_type,
            source=f"connector:{event.connector_id}",
            game_id=game.id,
            payload=stored_payload,
            occurred_at=occurred,
            clock=clock,
        )
        if event.event_type != "achievement_unlock":
            return ConnectorRecordResult(event_id=event_id, created=created, unlocked=False)

        assert event.achievement_key is not None and event.title is not None
        achievement_id = _ensure_achievement(
            conn,
            game_id=game.id,
            source=CONNECTOR_SOURCE,
            key=event.achievement_key,
            title=event.title,
            description=event.description,
            now_iso=now_iso,
        )
        cur = conn.execute(
            """
            INSERT INTO achievement_unlocks
                (achievement_id, unlocked_at, verification_level, origin, event_id, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (achievement_id) DO NOTHING
            """,
            (
                achievement_id,
                to_iso(occurred),
                CONNECTOR_VERIFICATION_LEVEL,
                CONNECTOR_ORIGIN,
                event_id,
                now_iso,
            ),
        )
        was_unlocked = cur.rowcount == 1
        if was_unlocked:
            sync_derived_platinums(conn, game_id=game.id, clock=clock)
        return ConnectorRecordResult(
            event_id=event_id,
            created=created,
            unlocked=was_unlocked,
            achievement_id=achievement_id,
        )


def record_manual_achievement(
    conn: sqlite3.Connection,
    *,
    game_id: int | None,
    key: str,
    title: str,
    description: str | None = None,
    clock: Clock = utc_now,
) -> tuple[UnlockRecord, bool]:
    """Record a self-reported manual achievement inside one transaction.

    Returns ``(unlock_record, created)``. Manual achievements are always tagged
    ``source='tracker_manual'``, ``verification_level='self_reported'``,
    ``origin='manual'`` so they remain distinct from rules and imports.
    """
    clean_key = key.strip()
    clean_title = title.strip()
    clean_desc = description.strip() if description and description.strip() else None
    if not clean_key:
        raise ValueError("achievement key must not be empty")
    if not clean_title:
        raise ValueError("achievement title must not be empty")
    if game_id is not None:
        exists = conn.execute("SELECT 1 FROM games WHERE id = ?", (game_id,)).fetchone()
        if exists is None:
            raise UnknownGameError(f"no game with id {game_id}")

    now = clock()
    now_iso = to_iso(now)
    scope_tag = f"game:{game_id}" if game_id is not None else "global"
    with transaction(conn):
        achievement_id = _ensure_achievement(
            conn,
            game_id=game_id,
            source=MANUAL_SOURCE,
            key=clean_key,
            title=clean_title,
            description=clean_desc,
            now_iso=now_iso,
        )
        event_id, _ = record_event(
            conn,
            idempotency_key=f"manual:{scope_tag}:{clean_key}",
            event_type="manual_unlock",
            source=MANUAL_ORIGIN,
            game_id=game_id,
            payload={"key": clean_key, "title": clean_title},
            occurred_at=now,
            clock=clock,
        )
        cur = conn.execute(
            """
            INSERT INTO achievement_unlocks
                (achievement_id, unlocked_at, verification_level, origin, event_id, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (achievement_id) DO NOTHING
            """,
            (
                achievement_id,
                now_iso,
                MANUAL_VERIFICATION_LEVEL,
                MANUAL_ORIGIN,
                event_id,
                now_iso,
            ),
        )
        created = cur.rowcount == 1
    records = _fetch_unlocks_by_ids(conn, [achievement_id])
    return records[0], created


def record_imported_achievements(
    conn: sqlite3.Connection,
    *,
    game_id: int,
    items: Sequence[ImportedAchievement],
    source: str,
    origin: str,
    verification_level: str,
    adapter_id: str,
    clock: Clock = utc_now,
) -> ImportRecordSummary:
    """Record Layer 3 / plugin achievements transactionally with explicit provenance.

    Imported achievements keep ``source`` ('platform_import' / 'emulator' /
    'game_connector') separate from 'tracker_auto' and 'tracker_manual'.
    """
    if conn.execute("SELECT 1 FROM games WHERE id = ?", (game_id,)).fetchone() is None:
        raise UnknownGameError(f"no game with id {game_id}")

    now = clock()
    now_iso = to_iso(now)
    newly = 0
    already = 0

    with transaction(conn):
        for item in items:
            achievement_id = _ensure_achievement(
                conn,
                game_id=game_id,
                source=source,
                key=item.key,
                title=item.title,
                description=item.description,
                now_iso=now_iso,
                platform=item.platform or adapter_id,
                grade=item.grade,
                icon_url=item.icon_url,
                icon_locked_url=item.icon_locked_url,
                is_hidden=item.is_hidden,
                rarity_percent=item.rarity_percent,
            )
            if item.progress_target is not None and item.progress_target > 0:
                p_cur = (
                    float(item.progress_target)
                    if item.achieved
                    else float(item.progress_current or 0.0)
                )
                conn.execute(
                    """
                    UPDATE achievements
                    SET progress_current = CASE
                            WHEN progress_current IS NULL OR ? > progress_current THEN ?
                            ELSE progress_current
                        END,
                        progress_target = ?,
                        progress_unit = coalesce(?, progress_unit)
                    WHERE id = ?
                    """,
                    (p_cur, p_cur, float(item.progress_target), item.progress_unit, achievement_id),
                )
            if item.group_id is not None or item.group_name is not None or item.is_dlc:
                conn.execute(
                    """
                    UPDATE achievements
                    SET group_id = coalesce(?, group_id),
                        group_name = coalesce(?, group_name),
                        is_dlc = CASE WHEN ? = 1 THEN 1 ELSE is_dlc END
                    WHERE id = ?
                    """,
                    (
                        item.group_id,
                        item.group_name,
                        1 if item.is_dlc else 0,
                        achievement_id,
                    ),
                )
            if not item.achieved:
                continue
            occurred = item.unlocked_at or now
            event_id, _ = record_event(
                conn,
                idempotency_key=f"import:{adapter_id}:game:{game_id}:{item.key}",
                event_type="adapter_import",
                source=f"adapter:{adapter_id}",
                game_id=game_id,
                payload=item.payload or {},
                occurred_at=occurred,
                clock=clock,
            )
            cur = conn.execute(
                """
                INSERT INTO achievement_unlocks
                    (achievement_id, unlocked_at, verification_level, origin, event_id, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (achievement_id) DO NOTHING
                """,
                (
                    achievement_id,
                    to_iso(occurred),
                    verification_level,
                    origin,
                    event_id,
                    now_iso,
                ),
            )
            if cur.rowcount == 1:
                newly += 1
            else:
                # If the user previously marked this trophy temporarily as self_reported,
                # upgrade it cleanly to the verified unlock when real proof arrives.
                if verification_level in ("platform_verified", "connector_reported", "rule_derived"):
                    up = conn.execute(
                        """
                        UPDATE achievement_unlocks
                        SET unlocked_at = ?, verification_level = ?, origin = ?, event_id = ?, recorded_at = ?
                        WHERE achievement_id = ? AND verification_level = 'self_reported'
                        """,
                        (
                            to_iso(occurred),
                            verification_level,
                            origin,
                            event_id,
                            now_iso,
                            achievement_id,
                        ),
                    )
                    if up.rowcount == 1:
                        newly += 1
                    else:
                        already += 1
                else:
                    already += 1

    if game_id is not None:
        sync_derived_platinums(conn, game_id=game_id, clock=clock)

    return ImportRecordSummary(
        definitions_seen=len(items),
        newly_unlocked=newly,
        already_unlocked=already,
    )


MIN_NON_PLATINUM_FOR_DERIVED_PLATINUM = 5


def sync_derived_platinums(
    conn: sqlite3.Connection,
    *,
    game_id: int | None = None,
    clock: Clock = utc_now,
) -> list[dict[str, object]]:
    """Auto-unlock locked Platinum trophies when 100% of other game trophies are verified unlocked.

    Strict anti-cheese rules:
    * Only triggers on real games (``category = 'game'``) with at least
      ``MIN_NON_PLATINUM_FOR_DERIVED_PLATINUM`` non-Platinum trophies.
    * Every non-Platinum trophy in the unified view must be unlocked via a
      verified source (``platform_import``, ``game_connector``, or ``emulator``
      — never ``self_reported`` / ``tracker_manual``).
    * Recorded honestly with ``verification_level='rule_derived'`` and
      ``origin='rules_engine'``, firing a real Platinum event in ``/api/v1/events``.
    """
    from .dedup import load_deduplicated_achievements

    sql = """
        SELECT DISTINCT a.game_id
        FROM achievements a
        JOIN games g ON g.id = a.game_id
        LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
        WHERE g.category = 'game'
          AND g.hidden = 0
          AND lower(coalesce(a.grade, '')) = 'platinum'
          AND u.achievement_id IS NULL
    """
    params: tuple = ()
    if game_id is not None:
        sql += " AND a.game_id = ?"
        params = (game_id,)
    candidate_gids = [int(r[0]) for r in conn.execute(sql, params).fetchall()]
    if not candidate_gids:
        return []

    now_iso = to_iso(clock())
    awarded: list[dict[str, object]] = []

    with transaction(conn):
        for gid in candidate_gids:
            unified = load_deduplicated_achievements(conn, game_id=gid)
            platinums = [x for x in unified if str(x.get("grade") or "").lower() == "platinum"]
            non_plats = [
                x
                for x in unified
                if str(x.get("grade") or "").lower() != "platinum"
                and not bool(x.get("is_dlc"))
                and str(x.get("source") or "") in ("platform_import", "game_connector", "emulator")
            ]
            if not platinums or len(non_plats) < MIN_NON_PLATINUM_FOR_DERIVED_PLATINUM:
                continue
            if not all(
                bool(x.get("unlocked"))
                and str(x.get("source") or "") != "tracker_manual"
                and str(x.get("verification_level") or "") != "self_reported"
                for x in non_plats
            ):
                continue
            # Use the latest verified unlock timestamp among non-Platinum trophies (or now)
            dated = [str(x["unlocked_at"]) for x in non_plats if x.get("unlocked_at")]
            plat_unlocked_at = max(dated) if dated else now_iso

            for p in platinums:
                if p.get("unlocked"):
                    continue
                aid = int(p["achievement_id"])
                cur = conn.execute(
                    """
                    INSERT INTO achievement_unlocks
                        (achievement_id, unlocked_at, verification_level, origin, event_id, recorded_at)
                    VALUES (?, ?, ?, ?, NULL, ?)
                    ON CONFLICT (achievement_id) DO NOTHING
                    """,
                    (aid, plat_unlocked_at, RULE_VERIFICATION_LEVEL, RULE_ORIGIN, now_iso),
                )
                if cur.rowcount == 1:
                    awarded.append({"achievement_id": aid, "game_id": gid, "title": str(p.get("title") or "Platinum")})
    return awarded


def record_rule_matches(
    conn: sqlite3.Connection,
    matches: Sequence[RuleMatch],
    *,
    clock: Clock = utc_now,
) -> list[UnlockRecord]:
    """Record satisfied rule matches transactionally; return newly unlocked rows."""
    if not matches:
        return []
    now = clock()
    now_iso = to_iso(now)
    newly_unlocked_ids: list[int] = []

    with transaction(conn):
        for match in matches:
            achievement_id = _ensure_rule_achievement(conn, match.rule, match.game_id, now_iso)
            scope_tag = f"game:{match.game_id}" if match.game_id is not None else "global"
            event_id, _ = record_event(
                conn,
                idempotency_key=f"rule:{scope_tag}:{match.rule.key}",
                event_type="rule_unlocked",
                source=RULE_ORIGIN,
                game_id=match.game_id,
                payload=match.evidence,
                occurred_at=match.unlocked_at,
                clock=clock,
            )
            cur = conn.execute(
                """
                INSERT INTO achievement_unlocks
                    (achievement_id, unlocked_at, verification_level, origin, event_id, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (achievement_id) DO NOTHING
                """,
                (
                    achievement_id,
                    to_iso(match.unlocked_at),
                    RULE_VERIFICATION_LEVEL,
                    RULE_ORIGIN,
                    event_id,
                    now_iso,
                ),
            )
            if cur.rowcount == 1:
                newly_unlocked_ids.append(achievement_id)

    if not newly_unlocked_ids:
        return []
    return _fetch_unlocks_by_ids(conn, newly_unlocked_ids)


def manual_toggle_achievement_unlock(
    conn: sqlite3.Connection,
    achievement_id: int,
    *,
    unlocked: bool,
    clock: Clock = utc_now,
) -> tuple[bool, str, str | None]:
    """Temporarily mark an existing catalog achievement unlocked (self_reported, 0 XP) or undo it.

    Never overwrites or removes verified unlocks (``platform_verified``,
    ``connector_reported``, ``rule_derived``).
    Returns ``(changed, title, verification_level)``.
    """
    row = conn.execute(
        "SELECT id, game_id, title FROM achievements WHERE id = ?",
        (achievement_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"no achievement with id {achievement_id}")
    title = str(row["title"])
    gid = int(row["game_id"]) if row["game_id"] is not None else None
    existing = conn.execute(
        "SELECT verification_level FROM achievement_unlocks WHERE achievement_id = ?",
        (achievement_id,),
    ).fetchone()

    if unlocked:
        if existing is not None:
            return False, title, str(existing["verification_level"])
        now = clock()
        now_iso = to_iso(now)
        with transaction(conn):
            event_id, _ = record_event(
                conn,
                idempotency_key=f"manual-toggle:{achievement_id}:{now_iso}",
                event_type="manual_achievement_toggle",
                source=MANUAL_ORIGIN,
                game_id=gid,
                payload={"achievement_id": achievement_id, "unlocked": True},
                occurred_at=now,
                clock=clock,
            )
            cur = conn.execute(
                """
                INSERT INTO achievement_unlocks
                    (achievement_id, unlocked_at, verification_level, origin, event_id, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (achievement_id) DO NOTHING
                """,
                (
                    achievement_id,
                    now_iso,
                    MANUAL_VERIFICATION_LEVEL,
                    MANUAL_ORIGIN,
                    event_id,
                    now_iso,
                ),
            )
        return cur.rowcount == 1, title, MANUAL_VERIFICATION_LEVEL

    # Undo: only permitted for self_reported unlocks (never erase verified proof).
    if existing is None:
        return False, title, None
    vlevel = str(existing["verification_level"])
    if vlevel != MANUAL_VERIFICATION_LEVEL:
        raise ValueError(
            f"cannot undo verified unlock ({vlevel}); only self_reported unlocks can be undone"
        )
    with transaction(conn):
        cur = conn.execute(
            "DELETE FROM achievement_unlocks WHERE achievement_id = ? AND verification_level = ?",
            (achievement_id, MANUAL_VERIFICATION_LEVEL),
        )
    return cur.rowcount == 1, title, None


def evaluate_database(
    conn: sqlite3.Connection,
    rules: Sequence[Rule] | None = None,
    *,
    clock: Clock = utc_now,
) -> list[UnlockRecord]:
    """Evaluate declarative rules against the database inside one transaction.

    Returns only the achievements that unlocked on this run; calling twice in
    a row is harmless and returns an empty list the second time.
    """
    active_rules = list(rules) if rules is not None else load_default_rules()
    with transaction(conn):
        facts = load_session_facts(conn)
        game_ids = [int(r[0]) for r in conn.execute("SELECT id FROM games")]
        matches = evaluate_rules(active_rules, facts, game_ids=game_ids)
        return record_rule_matches(conn, matches, clock=clock)


def _fetch_unlocks_by_ids(conn: sqlite3.Connection, ids: Sequence[int]) -> list[UnlockRecord]:
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT a.id AS achievement_id, a.game_id, g.name AS game_name, a.key, a.title,
               a.description, a.source, a.platform, a.grade, a.icon_path, a.icon_locked_path,
               u.verification_level, u.origin, u.unlocked_at, u.recorded_at, u.event_id
        FROM achievement_unlocks u
        JOIN achievements a ON a.id = u.achievement_id
        LEFT JOIN games g ON g.id = a.game_id
        WHERE a.id IN ({placeholders})
        ORDER BY u.unlocked_at, a.id
        """,
        tuple(ids),
    ).fetchall()
    return [_row_to_record(r) for r in rows]


def list_unlocks(conn: sqlite3.Connection, *, game_id: int | None = None) -> list[UnlockRecord]:
    """List recorded achievement unlocks (optionally filtered to one game)."""
    sql = """
        SELECT a.id AS achievement_id, a.game_id, g.name AS game_name, a.key, a.title,
               a.description, a.source, a.platform, a.grade, a.icon_path, a.icon_locked_path,
               u.verification_level, u.origin, u.unlocked_at, u.recorded_at, u.event_id
        FROM achievement_unlocks u
        JOIN achievements a ON a.id = u.achievement_id
        LEFT JOIN games g ON g.id = a.game_id
    """
    params: tuple = ()
    if game_id is not None:
        sql += " WHERE a.game_id = ?"
        params = (game_id,)
    sql += " ORDER BY u.unlocked_at DESC, a.id DESC"
    return [_row_to_record(r) for r in conn.execute(sql, params)]


def _row_to_record(row: sqlite3.Row) -> UnlockRecord:
    return UnlockRecord(
        achievement_id=int(row["achievement_id"]),
        game_id=int(row["game_id"]) if row["game_id"] is not None else None,
        game_name=row["game_name"],
        key=row["key"],
        title=row["title"],
        description=row["description"],
        source=row["source"],
        verification_level=row["verification_level"],
        origin=row["origin"],
        unlocked_at=row["unlocked_at"],
        recorded_at=row["recorded_at"],
        event_id=int(row["event_id"]) if row["event_id"] is not None else None,
        platform=row["platform"],
        grade=row["grade"],
        icon_path=row["icon_path"],
        icon_locked_path=row["icon_locked_path"],
    )
