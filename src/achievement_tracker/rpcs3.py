"""Read-only RPCS3 PS3 emulator trophy reader and local icon importer.

Why this exists:
* RPCS3 stores each PS3 game's trophy definitions in ``TROPCONF.SFM`` (XML),
  real trophy PNGs (``TROP000.PNG``.. + ``ICON0.PNG``), and live unlock state
  in ``TROPUSR.DAT`` under ``dev_hdd0/home/<user>/trophy/<NPWR_ID>/``.
* Reading those local files is 100% read-only, works completely offline,
  requires zero memory reading or injection, and records unlocks transparently
  with ``source='emulator'``, ``origin='emulator'``, and
  ``verification_level='connector_reported'``.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import struct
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
from .timeutil import Clock, utc_now
from .unlocks import ImportRecordSummary, record_imported_achievements

MAX_RPCS3_FILE_BYTES = 4 * 1024 * 1024
_MAX_DISCOVERY_DEPTH = 7
_TROPUSR_MAGIC = 0x818F54AD
_PS3_EPOCH_OFFSET_SECONDS = 62135596800  # seconds between 0001-01-01 and 1970-01-01
_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TTYPE_TO_GRADE = {
    "P": "platinum",
    "G": "gold",
    "S": "silver",
    "B": "bronze",
}


class RPCS3Error(RuntimeError):
    """Could not parse or read an RPCS3 trophy directory."""


@dataclass(frozen=True)
class RPCS3TrophySet:
    trophy_dir: Path
    title: str
    np_comm_id: str
    achievements: tuple[ImportedAchievement, ...]


@dataclass(frozen=True)
class RPCS3SyncResult:
    game_id: int
    game_name: str
    np_comm_id: str
    created_game: bool
    summary: ImportRecordSummary
    icons_cached: int


def _safe_segment(raw: str) -> str:
    clean = _SAFE_DIR_RE.sub("_", raw.strip()).strip("._")
    return clean[:64] or "unknown"


def _ps3_usec_to_utc(raw_usec: int) -> datetime | None:
    """Convert PS3 Gregorian microseconds (since 0001-01-01 UTC) to UTC datetime."""
    if raw_usec <= 0:
        return None
    unix_sec = (raw_usec / 1_000_000.0) - _PS3_EPOCH_OFFSET_SECONDS
    # Sanity-bound between 2005-01-01 and 2100-01-01.
    if unix_sec < 1_104_537_600 or unix_sec > 4_102_444_800:
        return None
    try:
        return datetime.fromtimestamp(unix_sec, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def parse_tropusr_dat(path: str | Path) -> dict[int, tuple[bool, datetime | None]]:
    """Parse RPCS3/PS3 ``TROPUSR.DAT`` Table Type 6 entries -> ``{trophy_id: (unlocked, unlocked_at)}``."""
    p = Path(path)
    if not p.is_file():
        return {}
    size = p.stat().st_size
    if size < 0x30 or size > MAX_RPCS3_FILE_BYTES:
        raise RPCS3Error(f"TROPUSR.DAT size {size} out of safe bounds")
    data = p.read_bytes()
    magic, _unk1, tables_count, _unk2 = struct.unpack_from(">IIII", data, 0)
    if magic != _TROPUSR_MAGIC:
        raise RPCS3Error(f"invalid TROPUSR.DAT magic 0x{magic:08x}")
    if tables_count > 64:
        raise RPCS3Error(f"unreasonable TROPUSR.DAT table count {tables_count}")

    states: dict[int, tuple[bool, datetime | None]] = {}
    tbl_pos = 0x30
    for _ in range(tables_count):
        if tbl_pos + 0x20 > len(data):
            break
        ttype, entry_size, _seq, entry_count, offset, _res = struct.unpack_from(
            ">IIIIQQ", data, tbl_pos
        )
        tbl_pos += 0x20
        if ttype != 6:
            continue
        if entry_size < 0x30 or entry_count > 4096:
            continue
        for idx in range(entry_count):
            epos = offset + idx * entry_size
            if epos + 0x30 > len(data):
                break
            entry_type = struct.unpack_from(">I", data, epos)[0]
            if entry_type != 6:
                continue
            trophy_id, trophy_state, _u1, _u2, ts1, ts2 = struct.unpack_from(
                ">IIIIQQ", data, epos + 0x10
            )
            unlocked = trophy_state != 0
            ts = _ps3_usec_to_utc(ts1) or _ps3_usec_to_utc(ts2) if unlocked else None
            states[int(trophy_id)] = (unlocked, ts)
    return states


def parse_rpcs3_trophy_dir(trophy_dir: str | Path) -> RPCS3TrophySet:
    """Parse one RPCS3 trophy directory containing ``TROPCONF.SFM`` and optional ``TROPUSR.DAT``."""
    tdir = Path(trophy_dir)
    if tdir.is_file():
        tdir = tdir.parent
    conf = next(
        (tdir / name for name in ("TROPCONF.SFM", "TROP.SFM", "tropconf.sfm") if (tdir / name).is_file()),
        None,
    )
    if conf is None:
        raise RPCS3Error(f"no TROPCONF.SFM found in {tdir}")
    size = conf.stat().st_size
    if size <= 0 or size > MAX_RPCS3_FILE_BYTES:
        raise RPCS3Error(f"TROPCONF.SFM size {size} out of safe bounds")
    raw = conf.read_bytes()
    # Some SFM files have trailing NUL padding after </trophyconf>.
    raw_clean = raw.rstrip(b"\x00").strip()
    upper_head = raw_clean[:4096].upper()
    if b"<!DOCTYPE" in upper_head or b"<!ENTITY" in upper_head:
        raise RPCS3Error("refusing XML containing DOCTYPE or ENTITY declarations")
    try:
        root = ET.fromstring(raw_clean)
    except ET.ParseError as exc:
        raise RPCS3Error(f"invalid TROPCONF.SFM in {tdir}: {exc}") from exc

    np_el = root.find("npcommid")
    np_comm_id = (
        np_el.text.strip()
        if np_el is not None and np_el.text and np_el.text.strip()
        else _safe_segment(tdir.name)
    )
    title_el = root.find("title-name")
    title = (
        title_el.text.strip()
        if title_el is not None and title_el.text and title_el.text.strip()
        else np_comm_id
    )

    tropusr = next(
        (tdir / name for name in ("TROPUSR.DAT", "tropusr.dat") if (tdir / name).is_file()),
        None,
    )
    user_states = parse_tropusr_dat(tropusr) if tropusr is not None else {}

    achievements: list[ImportedAchievement] = []
    for trophy_el in root.findall("trophy"):
        tid_raw = (trophy_el.attrib.get("id") or "").strip()
        if not tid_raw or not tid_raw.isdigit():
            continue
        tid_num = int(tid_raw)
        name_el = trophy_el.find("name")
        detail_el = trophy_el.find("detail")
        t_name = (
            name_el.text.strip()
            if name_el is not None and name_el.text and name_el.text.strip()
            else f"Trophy {tid_raw}"
        )
        t_desc = (
            detail_el.text.strip()
            if detail_el is not None and detail_el.text and detail_el.text.strip()
            else None
        )
        grade = _TTYPE_TO_GRADE.get((trophy_el.attrib.get("ttype") or "").strip().upper())
        is_hidden = (trophy_el.attrib.get("hidden") or "").strip().lower() in ("yes", "true", "1")
        achieved, unlocked_at = user_states.get(tid_num, (False, None))

        achievements.append(
            ImportedAchievement(
                key=f"ps3_trophy_{tid_num:03d}",
                title=t_name,
                description=t_desc,
                achieved=achieved,
                unlocked_at=unlocked_at,
                payload={
                    "emulator": "rpcs3",
                    "np_comm_id": np_comm_id,
                    "trophy_id": f"{tid_num:03d}",
                },
                platform="rpcs3",
                grade=grade,
                is_hidden=is_hidden,
            )
        )

    return RPCS3TrophySet(
        trophy_dir=tdir,
        title=title,
        np_comm_id=np_comm_id,
        achievements=tuple(achievements),
    )


def discover_rpcs3_trophy_dirs(roots: Iterable[str | Path]) -> list[Path]:
    """Find directories containing ``TROPCONF.SFM`` under the given RPCS3 roots."""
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
            if entry.is_file() and entry.name.upper() in ("TROPCONF.SFM", "TROP.SFM"):
                key = str(directory.resolve()).casefold()
                if key not in seen:
                    seen.add(key)
                    found.append(directory)
                return
        for entry in entries:
            if entry.is_dir() and not entry.is_symlink():
                _walk(entry, depth + 1)

    for raw in roots:
        p = Path(raw)
        try:
            if p.is_file() and p.name.upper() in ("TROPCONF.SFM", "TROP.SFM", "TROPUSR.DAT"):
                p = p.parent
            if p.is_dir():
                _walk(p, 0)
        except OSError:
            continue
    return found


def _copy_local_image(src: Path, bucket: str, seed: str, cache_root: Path) -> str | None:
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
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
    dest = cache_root / bucket / f"{digest}{ext}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_file() or dest.stat().st_size != len(data):
        dest.write_bytes(data)
    return dest.relative_to(cache_root).as_posix()


def _find_icon_file(directory: Path, stem: str) -> Path | None:
    target = stem.casefold()
    try:
        for child in directory.iterdir():
            if child.is_file() and child.stem.casefold() == target:
                return child
    except OSError:
        return None
    return None


def sync_rpcs3_trophy_dir(
    conn: sqlite3.Connection,
    trophy_dir: str | Path,
    *,
    game_name_override: str | None = None,
    cache_root: Path | None = None,
    clock: Clock = utc_now,
) -> RPCS3SyncResult:
    """Import or refresh one RPCS3 trophy directory into SQLite with local PNG icons."""
    tset = parse_rpcs3_trophy_dir(trophy_dir)
    target_name = (game_name_override or tset.title).strip() or tset.np_comm_id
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
        adapter_id="rpcs3",
        clock=clock,
    )

    icons_cached = 0
    croot = cache_root or (default_data_dir() / "cache" / "icons")
    safe_np = _safe_segment(tset.np_comm_id)
    with transaction(conn):
        for ach in tset.achievements:
            tid = str((ach.payload or {}).get("trophy_id") or "").zfill(3)
            icon_file = _find_icon_file(tset.trophy_dir, f"TROP{tid}")
            if icon_file is None:
                continue
            rel = _copy_local_image(icon_file, "rpcs3", f"rpcs3:{safe_np}:TROP{tid}", croot)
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

        game_row = conn.execute("SELECT icon_path FROM games WHERE id = ?", (game_id,)).fetchone()
        if game_row is not None and not game_row["icon_path"]:
            cover = _find_icon_file(tset.trophy_dir, "ICON0")
            if cover is not None:
                rel_cover = _copy_local_image(cover, "games", f"rpcs3:{safe_np}:ICON0", croot)
                if rel_cover:
                    conn.execute("UPDATE games SET icon_path = ? WHERE id = ?", (rel_cover, game_id))

    return RPCS3SyncResult(
        game_id=game_id,
        game_name=game_name,
        np_comm_id=tset.np_comm_id,
        created_game=created_game,
        summary=summary,
        icons_cached=icons_cached,
    )
