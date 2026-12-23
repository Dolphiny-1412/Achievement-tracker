"""User-defined custom game collections (e.g., Co-op, Soulsborne, Platinum Hunt)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Iterable

from .db import transaction
from .timeutil import Clock, to_iso, utc_now

VALID_COLLECTION_COLORS = frozenset({"accent", "gold", "platinum", "emerald", "rose", "violet"})


class CollectionError(ValueError):
    """Invalid collection name, unknown collection, or unknown game."""


@dataclass(frozen=True)
class GameCollection:
    id: int
    name: str
    color: str
    created_at: str
    game_ids: tuple[int, ...] = ()


def list_collections(conn: sqlite3.Connection) -> list[GameCollection]:
    """Return all user collections ordered alphabetically with their member game IDs."""
    try:
        rows = conn.execute(
            "SELECT id, name, color, created_at FROM game_collections ORDER BY name COLLATE NOCASE"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    members: dict[int, list[int]] = {}
    for m in conn.execute(
        """
        SELECT ci.collection_id, ci.game_id
        FROM game_collection_items ci
        JOIN games g ON g.id = ci.game_id
        WHERE coalesce(g.hidden, 0) = 0
        ORDER BY ci.added_at
        """
    ):
        members.setdefault(int(m["collection_id"]), []).append(int(m["game_id"]))
    return [
        GameCollection(
            id=int(r["id"]),
            name=str(r["name"]),
            color=str(r["color"] or "accent"),
            created_at=str(r["created_at"]),
            game_ids=tuple(members.get(int(r["id"]), ())),
        )
        for r in rows
    ]


def create_collection(
    conn: sqlite3.Connection,
    name: str,
    *,
    color: str = "accent",
    clock: Clock = utc_now,
) -> GameCollection:
    clean = name.strip()
    if not clean:
        raise CollectionError("collection name must not be empty")
    if len(clean) > 48:
        raise CollectionError("collection name must be 48 characters or fewer")
    col = (color or "accent").strip().lower()
    if col not in VALID_COLLECTION_COLORS:
        col = "accent"
    now_iso = to_iso(clock())
    with transaction(conn):
        try:
            cur = conn.execute(
                "INSERT INTO game_collections (name, color, created_at) VALUES (?, ?, ?)",
                (clean, col, now_iso),
            )
        except sqlite3.IntegrityError as exc:
            raise CollectionError(f"a collection named {clean!r} already exists") from exc
        cid = int(cur.lastrowid)
    return GameCollection(id=cid, name=clean, color=col, created_at=now_iso, game_ids=())


def delete_collection(conn: sqlite3.Connection, collection_id: int) -> str:
    with transaction(conn):
        row = conn.execute(
            "SELECT name FROM game_collections WHERE id = ?", (collection_id,)
        ).fetchone()
        if row is None:
            raise CollectionError(f"no collection with id {collection_id}")
        conn.execute("DELETE FROM game_collections WHERE id = ?", (collection_id,))
        return str(row["name"])


def set_game_collections(
    conn: sqlite3.Connection,
    game_id: int,
    collection_ids: Iterable[int],
    *,
    clock: Clock = utc_now,
) -> list[int]:
    """Replace the set of collections that ``game_id`` belongs to."""
    now_iso = to_iso(clock())
    clean_ids = sorted({int(x) for x in collection_ids})
    with transaction(conn):
        grow = conn.execute("SELECT id FROM games WHERE id = ?", (game_id,)).fetchone()
        if grow is None:
            raise CollectionError(f"no game with id {game_id}")
        if clean_ids:
            placeholders = ",".join("?" for _ in clean_ids)
            valid = {
                int(r["id"])
                for r in conn.execute(
                    f"SELECT id FROM game_collections WHERE id IN ({placeholders})",
                    tuple(clean_ids),
                )
            }
            clean_ids = [cid for cid in clean_ids if cid in valid]
        conn.execute("DELETE FROM game_collection_items WHERE game_id = ?", (game_id,))
        for cid in clean_ids:
            conn.execute(
                "INSERT INTO game_collection_items (collection_id, game_id, added_at) VALUES (?, ?, ?)",
                (cid, game_id, now_iso),
            )
    return clean_ids
