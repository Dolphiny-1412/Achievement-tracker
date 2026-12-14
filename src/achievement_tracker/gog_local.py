"""Offline, keyless GOG Galaxy local achievement reader.

Why this exists:
* GOG Galaxy stores unlocked and locked achievement metadata locally in
  ``%ProgramData%\\GOG.com\\Galaxy\\storage\\galaxy-2.0.db`` (SQLite).
* Opens GOG's database strictly **read-only** (``mode=ro`` + ``PRAGMA query_only = ON``),
  never modifies GOG files, requires zero API keys or internet access, and
  records unlocks transparently with ``source='platform_import'``,
  ``origin='platform_import'``, ``verification_level='platform_verified'``,
  and ``platform='gog'``.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .plugins import ImportedAchievement
from .registry import (
    add_game,
    find_game_by_external_id,
    find_game_loose,
    set_external_id,
)
from .timeutil import Clock, from_iso, utc_now
from .unlocks import ImportRecordSummary, record_imported_achievements


class GogLocalError(RuntimeError):
    """Could not open or read GOG Galaxy's local SQLite cache."""


@dataclass(frozen=True)
class GogGameAchievements:
    release_key: str  # e.g. "gog_1207658924" or numeric product id
    product_id: str
    title: str
    achievements: tuple[ImportedAchievement, ...]


@dataclass(frozen=True)
class GogSyncSummary:
    games_synced: int
    games_created: int
    definitions_seen: int
    newly_unlocked: int
    already_unlocked: int


def default_gog_galaxy_db() -> Path | None:
    """Locate GOG Galaxy's local SQLite database on Windows if installed."""
    program_data = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    candidate = Path(program_data) / "GOG.com" / "Galaxy" / "storage" / "galaxy-2.0.db"
    try:
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def _parse_gog_date(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        if val <= 0:
            return None
        if val > 10_000_000_000:
            val //= 1000
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if s.isdigit():
            return _parse_gog_date(int(s))
        try:
            return from_iso(s)
        except ValueError:
            return None
    return None


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise GogLocalError(f"GOG Galaxy database not found: {db_path}")
    uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    except sqlite3.Error as exc:
        raise GogLocalError(f"could not open GOG Galaxy database read-only: {exc}") from exc


def _load_gog_titles(gconn: sqlite3.Connection) -> dict[str, str]:
    """Map GOG ``releaseKey`` -> game title from ``GamePieces`` (best-effort)."""
    titles: dict[str, str] = {}
    tables = {r[0] for r in gconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "GamePieces" not in tables or "GamePieceTypes" not in tables:
        return titles
    try:
        rows = gconn.execute(
            """
            SELECT gp.releaseKey, gp.value
            FROM GamePieces gp
            JOIN GamePieceTypes gpt ON gpt.id = gp.gamePieceTypeId
            WHERE gpt.type = 'title'
            """
        ).fetchall()
    except sqlite3.Error:
        return titles
    for row in rows:
        rk = str(row["releaseKey"] or "").strip()
        raw_val = row["value"]
        if not rk or not isinstance(raw_val, str):
            continue
        try:
            obj = json.loads(raw_val)
            if isinstance(obj, dict) and isinstance(obj.get("title"), str) and obj["title"].strip():
                titles[rk] = obj["title"].strip()
        except json.JSONDecodeError:
            continue
    return titles


def read_gog_local_achievements(gog_db_path: str | Path | None = None) -> list[GogGameAchievements]:
    """Read achievement lists & unlock states from GOG Galaxy's local SQLite cache."""
    target = Path(gog_db_path) if gog_db_path is not None else default_gog_galaxy_db()
    if target is None or not target.is_file():
        return []

    gconn = _open_readonly_sqlite(target)
    try:
        tables = {r[0] for r in gconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "GamePieces" not in tables or "GamePieceTypes" not in tables:
            return []
        titles = _load_gog_titles(gconn)

        # GOG Galaxy stores per-game achievement arrays in GamePieces (type='achievements').
        try:
            rows = gconn.execute(
                """
                SELECT gp.releaseKey, gp.value
                FROM GamePieces gp
                JOIN GamePieceTypes gpt ON gpt.id = gp.gamePieceTypeId
                WHERE gpt.type = 'achievements'
                """
            ).fetchall()
        except sqlite3.Error as exc:
            raise GogLocalError(f"failed querying GOG Galaxy achievements: {exc}") from exc

        results: list[GogGameAchievements] = []
        for row in rows:
            rk = str(row["releaseKey"] or "").strip()
            raw_val = row["value"]
            if not rk or not isinstance(raw_val, str):
                continue
            # Only import GOG-native entries (skip mirrored Steam/PSN entries inside Galaxy).
            if not rk.lower().startswith("gog_"):
                continue
            product_id = rk.split("_", 1)[1].strip()
            if not product_id:
                continue
            try:
                parsed = json.loads(raw_val)
            except json.JSONDecodeError:
                continue
            raw_list = parsed.get("achievements") if isinstance(parsed, dict) else parsed
            if not isinstance(raw_list, list) or not raw_list:
                continue

            items: list[ImportedAchievement] = []
            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                key = str(
                    entry.get("achievement_key")
                    or entry.get("achievement_id")
                    or entry.get("key")
                    or entry.get("id")
                    or ""
                ).strip()
                if not key:
                    continue
                name = str(entry.get("name") or entry.get("title") or key).strip() or key
                raw_desc = entry.get("description")
                desc = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
                unlocked_at = _parse_gog_date(entry.get("date_unlocked") or entry.get("unlock_time"))
                achieved = bool(unlocked_at is not None or entry.get("unlocked") is True)
                is_hidden = bool(entry.get("visible") is False or entry.get("hidden") is True)
                items.append(
                    ImportedAchievement(
                        key=key,
                        title=name,
                        description=desc,
                        achieved=achieved,
                        unlocked_at=unlocked_at if achieved else None,
                        payload={"gog_product_id": product_id, "release_key": rk},
                        platform="gog",
                        is_hidden=is_hidden,
                    )
                )
            if items:
                results.append(
                    GogGameAchievements(
                        release_key=rk,
                        product_id=product_id,
                        title=titles.get(rk, f"GOG {product_id}"),
                        achievements=tuple(items),
                    )
                )
        return results
    finally:
        gconn.close()


def sync_gog_local_achievements(
    conn: sqlite3.Connection,
    *,
    gog_db_path: str | Path | None = None,
    name_filter: str = "",
    clock: Clock = utc_now,
) -> GogSyncSummary:
    """Import offline GOG Galaxy achievements into SQLite, unifying by external ID or name."""
    catalogs = read_gog_local_achievements(gog_db_path)
    needle = name_filter.strip().casefold()
    games_synced = 0
    games_created = 0
    defs = 0
    newly = 0
    already = 0

    for g in catalogs:
        if needle and needle not in g.title.casefold():
            continue
        existing = find_game_by_external_id(conn, "gog", g.product_id) or find_game_loose(conn, g.title)
        if existing is None:
            gid = add_game(conn, g.title, clock=clock)
            games_created += 1
        else:
            gid = existing.id
        set_external_id(conn, gid, "gog", g.product_id, clock=clock)
        summary: ImportRecordSummary = record_imported_achievements(
            conn,
            game_id=gid,
            items=g.achievements,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="gog",
            clock=clock,
        )
        games_synced += 1
        defs += summary.definitions_seen
        newly += summary.newly_unlocked
        already += summary.already_unlocked

    return GogSyncSummary(
        games_synced=games_synced,
        games_created=games_created,
        definitions_seen=defs,
        newly_unlocked=newly,
        already_unlocked=already,
    )
