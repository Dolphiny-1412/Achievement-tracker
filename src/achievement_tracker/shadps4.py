"""Read-only shadPS4 emulator trophy reader and local icon importer.

Why this exists:
* Legitimate PS4 emulation (such as running Bloodborne via shadPS4) extracts
  each title's trophy XML (``TROP.XML``) and PNG trophy icons locally and
  updates ``unlockstate="true"`` + ``timestamp`` in real time as trophies are
  earned.
* Reading those local files is 100% read-only, works completely offline,
  requires zero memory access or injection, and records unlocks transparently
  with ``source='emulator'``, ``origin='emulator'``, and
  ``verification_level='connector_reported'``.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .db import transaction
from .icons import MAX_ICON_BYTES, detect_image_ext
from .paths import default_data_dir
from .plugins import ImportedAchievement
from .registry import add_game, find_game_loose
from .timeutil import Clock, from_iso, utc_now
from .unlocks import ImportRecordSummary, record_imported_achievements

MAX_TROP_XML_BYTES = 4 * 1024 * 1024
_MAX_DISCOVERY_DEPTH = 6
_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TTYPE_TO_GRADE = {
    "P": "platinum",
    "G": "gold",
    "S": "silver",
    "B": "bronze",
    "PLATINUM": "platinum",
    "GOLD": "gold",
    "SILVER": "silver",
    "BRONZE": "bronze",
}


class ShadPS4Error(RuntimeError):
    """Could not parse or read a shadPS4 trophy catalog."""


@dataclass(frozen=True)
class ShadPS4TrophySet:
    """Parsed trophy catalog from one ``TROP.XML`` file."""

    xml_path: Path
    title: str
    title_id: str
    np_comm_id: str | None
    achievements: tuple[ImportedAchievement, ...]
    icons_dir: Path | None


@dataclass(frozen=True)
class ShadPS4SyncResult:
    game_id: int
    game_name: str
    title_id: str
    created_game: bool
    summary: ImportRecordSummary
    icons_cached: int


def _safe_segment(raw: str) -> str:
    clean = _SAFE_DIR_RE.sub("_", raw.strip()).strip("._")
    return clean[:64] or "unknown"


def _parse_timestamp(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if text.isdigit():
        val = int(text)
        if val <= 0:
            return None
        # Handle milliseconds vs seconds defensively.
        if val > 10_000_000_000:
            val //= 1000
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    try:
        return from_iso(text)
    except ValueError:
        return None


def _infer_title_id(xml_path: Path, np_comm_id: str | None) -> str:
    for part in reversed(xml_path.parts[:-1]):
        up = part.upper()
        if re.match(r"^(CUSA|PPSA|NPWR)[0-9A-Z_]{4,}$", up):
            return up
    if np_comm_id:
        return np_comm_id.upper()
    return _safe_segment(xml_path.parent.parent.name or xml_path.parent.name)


def _find_icons_dir(xml_path: Path) -> Path | None:
    for candidate in (
        xml_path.parent.parent / "Icons",
        xml_path.parent.parent / "icons",
        xml_path.parent / "Icons",
        xml_path.parent,
    ):
        if candidate.is_dir():
            for child in candidate.iterdir():
                if child.is_file() and child.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                    return candidate
    return None


def parse_shadps4_trophy_xml(xml_path: str | Path) -> ShadPS4TrophySet:
    """Parse one shadPS4 ``TROP.XML`` safely (read-only, size-capped, no DTD/XXE)."""
    path = Path(xml_path)
    if not path.is_file():
        raise ShadPS4Error(f"trophy XML not found: {path}")
    size = path.stat().st_size
    if size <= 0 or size > MAX_TROP_XML_BYTES:
        raise ShadPS4Error(f"trophy XML size {size} out of safe bounds (max {MAX_TROP_XML_BYTES})")
    raw = path.read_bytes()
    upper_head = raw[:4096].upper()
    if b"<!DOCTYPE" in upper_head or b"<!ENTITY" in upper_head:
        raise ShadPS4Error("refusing XML containing DOCTYPE or ENTITY declarations")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ShadPS4Error(f"invalid trophy XML {path}: {exc}") from exc

    np_comm_el = root.find("npcommid")
    np_comm_id = (
        np_comm_el.text.strip() if np_comm_el is not None and np_comm_el.text else None
    )
    title_el = root.find("title-name")
    title = (
        title_el.text.strip()
        if title_el is not None and title_el.text and title_el.text.strip()
        else None
    )
    title_id = _infer_title_id(path, np_comm_id)
    if not title:
        title = title_id

    achievements: list[ImportedAchievement] = []
    for trophy_el in root.findall("trophy"):
        tid = (trophy_el.attrib.get("id") or "").strip()
        if not tid:
            continue
        name_el = trophy_el.find("name")
        detail_el = trophy_el.find("detail")
        t_name = (
            name_el.text.strip()
            if name_el is not None and name_el.text and name_el.text.strip()
            else f"Trophy {tid}"
        )
        t_desc = (
            detail_el.text.strip()
            if detail_el is not None and detail_el.text and detail_el.text.strip()
            else None
        )
        raw_ttype = (trophy_el.attrib.get("ttype") or "").strip().upper()
        grade = _TTYPE_TO_GRADE.get(raw_ttype)
        raw_hidden = (trophy_el.attrib.get("hidden") or "").strip().lower()
        is_hidden = raw_hidden in ("yes", "true", "1")
        raw_state = (trophy_el.attrib.get("unlockstate") or "").strip().lower()
        achieved = raw_state in ("true", "1", "yes")
        unlocked_at = _parse_timestamp(trophy_el.attrib.get("timestamp")) if achieved else None

        achievements.append(
            ImportedAchievement(
                key=f"trophy_{tid.zfill(3)}",
                title=t_name,
                description=t_desc,
                achieved=achieved,
                unlocked_at=unlocked_at,
                payload={
                    "emulator": "shadps4",
                    "title_id": title_id,
                    "np_comm_id": np_comm_id,
                    "trophy_id": tid,
                },
                platform="shadps4",
                grade=grade,
                is_hidden=is_hidden,
            )
        )

    return ShadPS4TrophySet(
        xml_path=path,
        title=title,
        title_id=title_id,
        np_comm_id=np_comm_id,
        achievements=tuple(achievements),
        icons_dir=_find_icons_dir(path),
    )


def default_shadps4_roots() -> list[Path]:
    """Return standard Windows/Linux shadPS4 user directories that currently exist."""
    candidates: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "shadPS4")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "shadPS4")
    home = Path.home()
    candidates.append(home / ".local" / "share" / "shadPS4")
    existing: list[Path] = []
    for p in candidates:
        try:
            if p.is_dir():
                existing.append(p)
        except OSError:
            continue
    return existing


def discover_shadps4_trophy_xmls(roots: Iterable[str | Path]) -> list[Path]:
    """Find ``TROP.XML`` files under the supplied shadPS4 directories (depth-bounded)."""
    found: list[Path] = []
    seen: set[str] = set()

    def _walk(directory: Path, depth: int) -> None:
        if depth > _MAX_DISCOVERY_DEPTH:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            return
        for entry in entries:
            if entry.is_file() and entry.name.upper() == "TROP.XML":
                key = str(entry.resolve()).casefold()
                if key not in seen:
                    seen.add(key)
                    found.append(entry)
            elif entry.is_dir() and not entry.is_symlink():
                _walk(entry, depth + 1)

    for raw in roots:
        p = Path(raw)
        if p.is_file() and p.name.upper() == "TROP.XML":
            key = str(p.resolve()).casefold()
            if key not in seen:
                seen.add(key)
                found.append(p)
        elif p.is_dir():
            _walk(p, 0)
    return found


def _copy_local_image(src: Path, platform_bucket: str, key_seed: str, cache_root: Path) -> str | None:
    """Validate raster magic bytes + size cap and copy one local trophy/game icon.

    Uses the standard ``<bucket>/<24-hex>.<ext>`` cache layout so icons pass
    :func:`icons.is_safe_cached_relpath` when served over ``/api/icons/``.
    """
    try:
        size = src.stat().st_size
    except OSError:
        return None
    if size <= 0 or size > MAX_ICON_BYTES:
        return None
    try:
        data = src.read_bytes()
    except OSError:
        return None
    ext = detect_image_ext(data)
    if ext is None:
        return None
    digest = hashlib.sha256(key_seed.encode("utf-8")).hexdigest()[:24]
    dest = cache_root / platform_bucket / f"{digest}{ext}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_file() or dest.stat().st_size != len(data):
        dest.write_bytes(data)
    return dest.relative_to(cache_root).as_posix()


def _find_icon_file(icons_dir: Path, stem: str) -> Path | None:
    target = stem.casefold()
    try:
        for child in icons_dir.iterdir():
            if child.is_file() and child.stem.casefold() == target:
                return child
    except OSError:
        return None
    return None


def sync_shadps4_trophy_xml(
    conn: sqlite3.Connection,
    xml_path: str | Path,
    *,
    game_name_override: str | None = None,
    cache_root: Path | None = None,
    clock: Clock = utc_now,
) -> ShadPS4SyncResult:
    """Import or refresh one shadPS4 ``TROP.XML`` into SQLite with local icons."""
    tset = parse_shadps4_trophy_xml(xml_path)
    target_name = (game_name_override or tset.title).strip() or tset.title_id
    existing = find_game_loose(conn, target_name)
    created_game = False
    if existing is None:
        game_id = add_game(conn, target_name, clock=clock)
        game_name = target_name
        created_game = True
    else:
        game_id = existing.id
        game_name = existing.name

    summary = record_imported_achievements(
        conn,
        game_id=game_id,
        items=tset.achievements,
        source="emulator",
        origin="emulator",
        verification_level="connector_reported",
        adapter_id="shadps4",
        clock=clock,
    )

    icons_cached = 0
    if tset.icons_dir is not None:
        croot = cache_root or (default_data_dir() / "cache" / "icons")
        safe_tid = _safe_segment(tset.title_id)
        with transaction(conn):
            for ach in tset.achievements:
                tid = str((ach.payload or {}).get("trophy_id") or "").zfill(3)
                icon_file = _find_icon_file(tset.icons_dir, f"TROP{tid}")
                if icon_file is None:
                    continue
                rel = _copy_local_image(
                    icon_file,
                    "shadps4",
                    f"shadps4:{safe_tid}:TROP{tid}",
                    croot,
                )
                if rel:
                    conn.execute(
                        """
                        UPDATE achievements
                        SET icon_path = ?
                        WHERE game_id = ? AND source = 'emulator' AND key = ?
                        """,
                        (rel, game_id, ach.key),
                    )
                    icons_cached += 1

            # Also backfill the game's cover icon from ICON0.PNG if missing.
            game_row = conn.execute(
                "SELECT icon_path FROM games WHERE id = ?", (game_id,)
            ).fetchone()
            if game_row is not None and not game_row["icon_path"]:
                cover = _find_icon_file(tset.icons_dir, "ICON0")
                if cover is not None:
                    rel_cover = _copy_local_image(
                        cover,
                        "games",
                        f"shadps4:{safe_tid}:ICON0",
                        croot,
                    )
                    if rel_cover:
                        conn.execute(
                            "UPDATE games SET icon_path = ? WHERE id = ?",
                            (rel_cover, game_id),
                        )

    return ShadPS4SyncResult(
        game_id=game_id,
        game_name=game_name,
        title_id=tset.title_id,
        created_game=created_game,
        summary=summary,
        icons_cached=icons_cached,
    )
