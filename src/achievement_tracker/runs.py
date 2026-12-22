"""Per-game Replay / Playthrough Runs (re-unlock achievements without losing permanent progress).

Permanent unlocks in ``achievement_unlocks`` and profile XP are never altered
by Replay Runs. Each run tracks its own independent set of re-unlocked
achievements in ``game_run_unlocks`` and auto-awards the game's Platinum
inside that run when 100% of Base Game non-Platinum achievements are re-earned.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Sequence

from .db import transaction
from .dedup import load_deduplicated_achievements
from .timeutil import Clock, to_iso, utc_now


class RunError(RuntimeError):
    """Invalid playthrough run operation."""


@dataclass(frozen=True)
class GameRun:
    id: int
    game_id: int
    name: str
    active: bool
    started_at: str
    ended_at: str | None
    unlocked_ids: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "game_id": self.game_id,
            "name": self.name,
            "active": self.active,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "unlock_count": len(self.unlocked_ids),
            "unlocked_ids": list(self.unlocked_ids),
        }


def list_game_runs(conn: sqlite3.Connection, game_id: int) -> list[GameRun]:
    """Return all Replay Runs for ``game_id`` (active run first, then newest)."""
    rows = conn.execute(
        """
        SELECT id, game_id, name, active, started_at, ended_at
        FROM game_runs
        WHERE game_id = ?
        ORDER BY active DESC, id DESC
        """,
        (game_id,),
    ).fetchall()
    if not rows:
        return []
    run_ids = [int(r["id"]) for r in rows]
    placeholders = ",".join("?" for _ in run_ids)
    unlock_map: dict[int, list[int]] = {rid: [] for rid in run_ids}
    for urow in conn.execute(
        f"SELECT run_id, achievement_id FROM game_run_unlocks WHERE run_id IN ({placeholders}) ORDER BY unlocked_at, achievement_id",
        run_ids,
    ):
        unlock_map[int(urow["run_id"])].append(int(urow["achievement_id"]))
    return [
        GameRun(
            id=int(r["id"]),
            game_id=int(r["game_id"]),
            name=str(r["name"]),
            active=bool(r["active"]),
            started_at=str(r["started_at"]),
            ended_at=str(r["ended_at"]) if r["ended_at"] else None,
            unlocked_ids=tuple(unlock_map.get(int(r["id"]), [])),
        )
        for r in rows
    ]


def start_game_run(
    conn: sqlite3.Connection,
    game_id: int,
    *,
    name: str | None = None,
    clock: Clock = utc_now,
) -> GameRun:
    """Start a fresh Replay Run for ``game_id`` (marks any prior active run ended)."""
    grow = conn.execute("SELECT id, name FROM games WHERE id = ?", (game_id,)).fetchone()
    if grow is None:
        raise RunError(f"no game with id {game_id}")
    now_iso = to_iso(clock())
    with transaction(conn):
        existing_count = int(
            conn.execute("SELECT COUNT(*) FROM game_runs WHERE game_id = ?", (game_id,)).fetchone()[0]
        )
        clean_name = (name or "").strip()[:60]
        if not clean_name:
            clean_name = f"Playthrough #{existing_count + 2}"
        conn.execute(
            "UPDATE game_runs SET active = 0, ended_at = coalesce(ended_at, ?) WHERE game_id = ? AND active = 1",
            (now_iso, game_id),
        )
        cur = conn.execute(
            "INSERT INTO game_runs (game_id, name, active, started_at, ended_at) VALUES (?, ?, 1, ?, NULL)",
            (game_id, clean_name, now_iso),
        )
        rid = int(cur.lastrowid)
    return GameRun(
        id=rid,
        game_id=game_id,
        name=clean_name,
        active=True,
        started_at=now_iso,
        ended_at=None,
        unlocked_ids=(),
    )


def end_game_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Mark a Replay Run as finished while preserving its history."""
    now_iso = to_iso(clock())
    with transaction(conn):
        row = conn.execute("SELECT id, game_id, name FROM game_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise RunError(f"no replay run with id {run_id}")
        conn.execute(
            "UPDATE game_runs SET active = 0, ended_at = coalesce(ended_at, ?) WHERE id = ?",
            (now_iso, run_id),
        )
    return {"id": int(row["id"]), "game_id": int(row["game_id"]), "name": str(row["name"]), "active": False}


def delete_game_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    """Delete a Replay Run (never touches permanent achievements or XP)."""
    with transaction(conn):
        row = conn.execute("SELECT id, game_id, name FROM game_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise RunError(f"no replay run with id {run_id}")
        conn.execute("DELETE FROM game_runs WHERE id = ?", (run_id,))
    return {"id": int(row["id"]), "game_id": int(row["game_id"]), "name": str(row["name"])}


def toggle_run_unlock(
    conn: sqlite3.Connection,
    run_id: int,
    achievement_id: int,
    *,
    unlocked: bool,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Re-unlock (or undo) an achievement inside a specific Replay Run without altering permanent unlocks."""
    now_iso = to_iso(clock())
    platinum_awarded: dict[str, Any] | None = None
    with transaction(conn):
        rrow = conn.execute(
            "SELECT id, game_id, name FROM game_runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if rrow is None:
            raise RunError(f"no replay run with id {run_id}")
        gid = int(rrow["game_id"])
        arow = conn.execute(
            "SELECT id, game_id, title, description, grade FROM achievements WHERE id = ?",
            (achievement_id,),
        ).fetchone()
        if arow is None or int(arow["game_id"] or -1) != gid:
            raise RunError(f"achievement {achievement_id} does not belong to game {gid}")

        if unlocked:
            conn.execute(
                "INSERT OR IGNORE INTO game_run_unlocks (run_id, achievement_id, unlocked_at) VALUES (?, ?, ?)",
                (run_id, achievement_id, now_iso),
            )
            # Auto-award the game's Platinum inside this replay run when all Base Game non-Platinums are re-earned!
            unified = load_deduplicated_achievements(conn, game_id=gid)
            run_done = {
                int(x[0])
                for x in conn.execute(
                    "SELECT achievement_id FROM game_run_unlocks WHERE run_id = ?",
                    (run_id,),
                )
            }
            platinums = [x for x in unified if str(x.get("grade") or "").lower() == "platinum"]
            non_plats = [
                x
                for x in unified
                if str(x.get("grade") or "").lower() != "platinum" and not bool(x.get("is_dlc"))
            ]
            if (
                platinums
                and len(non_plats) >= 1
                and all(int(x["achievement_id"]) in run_done for x in non_plats)
            ):
                for p in platinums:
                    pid = int(p["achievement_id"])
                    if pid not in run_done:
                        conn.execute(
                            "INSERT OR IGNORE INTO game_run_unlocks (run_id, achievement_id, unlocked_at) VALUES (?, ?, ?)",
                            (run_id, pid, now_iso),
                        )
                        platinum_awarded = {
                            "achievement_id": pid,
                            "title": str(p.get("title") or "Platinum"),
                            "description": p.get("description"),
                            "grade": "platinum",
                        }
        else:
            conn.execute(
                "DELETE FROM game_run_unlocks WHERE run_id = ? AND achievement_id = ?",
                (run_id, achievement_id),
            )

        total_in_run = int(
            conn.execute("SELECT COUNT(*) FROM game_run_unlocks WHERE run_id = ?", (run_id,)).fetchone()[0]
        )

    return {
        "ok": True,
        "run_id": run_id,
        "run_name": str(rrow["name"]),
        "game_id": gid,
        "achievement_id": achievement_id,
        "title": str(arow["title"]),
        "grade": arow["grade"],
        "unlocked": unlocked,
        "run_unlock_count": total_in_run,
        "platinum_awarded": platinum_awarded,
    }


def record_active_run_unlocks_by_keys(
    conn: sqlite3.Connection,
    game_id: int,
    unlocked_keys_with_times: Sequence[tuple[str, str | None]],
    *,
    clock: Clock = utc_now,
) -> int:
    """Auto-record achievements unlocked in a fresh local save into the game's active Replay Run."""
    if not unlocked_keys_with_times:
        return 0
    rrow = conn.execute(
        "SELECT id, started_at FROM game_runs WHERE game_id = ? AND active = 1 ORDER BY id DESC LIMIT 1",
        (game_id,),
    ).fetchone()
    if rrow is None:
        return 0
    run_id = int(rrow["id"])
    started_at = str(rrow["started_at"])
    now_iso = to_iso(clock())
    by_key = {
        str(r["key"]).casefold(): int(r["id"])
        for r in conn.execute("SELECT id, key FROM achievements WHERE game_id = ?", (game_id,))
    }
    added = 0
    with transaction(conn):
        for raw_key, ts_iso in unlocked_keys_with_times:
            # Only auto-count unlocks whose timestamp is at/after the run started (prevents old saves re-triggering)
            if ts_iso is None or ts_iso < started_at:
                continue
            aid = by_key.get(raw_key.casefold())
            if aid is None:
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO game_run_unlocks (run_id, achievement_id, unlocked_at) VALUES (?, ?, ?)",
                (run_id, aid, ts_iso or now_iso),
            )
            if cur.rowcount == 1:
                added += 1
    return added
