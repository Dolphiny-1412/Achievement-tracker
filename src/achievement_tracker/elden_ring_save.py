"""Read-only parser for Elden Ring ``ER0000.sl2`` and Seamless Co-op ``ER0000.co2`` saves.

Architecture boundary:
* Strictly read-only file inspection (pure stdlib ``struct``, never opens the
  game process, never modifies save files, zero Easy Anti-Cheat contact).
* Parses FromSoftware's unencrypted PC BND4 container (10 character slots +
  ``USER_DATA10`` profile summary for character names and exact playtime).
* Walks each active character slot sequentially (supporting all patch versions
  including ``version <= 81`` and post-DLC ``version >= 250``) to read:
  - ``PlayerGameData`` (level, matchmaking weapon level for +25/+10 detection)
  - Held & Storage Box inventories + ``GaitemMap`` (for all 4 Legendary
    collections with live ``current / target`` progress bars and restored Great
    Runes)
  - Fixed ``0x1BF99F``-byte ``EventFlags`` bitfield via BST block lookup (for
    all 30 boss defeat flags, 3 endings, Roundtable Hold, Great Rune, and
    Erdtree Aflame).
* Records unlocks with honest provenance (``source='game_connector'``,
  ``origin='connector'``, ``verification_level='connector_reported'``,
  ``adapter_id='elden_ring_save'``) and feeds monotonic save playtime via
  :func:`playtime.upsert_monotonic_platform_playtime`.
"""

from __future__ import annotations

import os
import sqlite3
import struct
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

from .playtime import upsert_monotonic_platform_playtime
from .plugins import ImportedAchievement
from .registry import find_game_by_external_id, find_game_loose
from .timeutil import Clock, to_iso, utc_now
from .unlocks import ImportRecordSummary, record_imported_achievements, sync_derived_platinums

ELDEN_RING_STEAM_APPID = "1245620"
_BND4_MAGIC = b"BND4"
_SLOT_STRIDE = 0x280010
_SLOT_DATA_OFFSET = 0x310
_SLOT_SIZE = 0x280000
_UD10_DATA_OFFSET = 0x19003B0
_UD10_ACTIVE_OFFSET = 0x1954
_UD10_PROFILES_OFFSET = 0x195E
_UD10_PROFILE_STRIDE = 0x24C
_EVENT_FLAGS_LEN = 0x1BF99F
_MAX_SAVE_BYTES = 64 * 1024 * 1024

# Minimal verified BST block map: flag_id // 1000 -> bst_pos (byte = bst_pos*125 + (flag_id%1000)//8)
_BST_BLOCK_POS: dict[int, int] = {
    0: 0,
    9: 9,
    71: 21,
}

# Verified Elden Ring event flag IDs mapped to Steam achievement keys (ACH01..ACH41)
_BOSS_AND_STORY_FLAGS: tuple[tuple[str, str, tuple[int, ...]], ...] = (
    # 3 Endings
    ("ACH01", "Elden Lord", (20,)),
    ("ACH02", "Age of the Stars", (21,)),
    ("ACH03", "Lord of Frenzied Flame", (22,)),
    # 30 Boss Achievements (verified 91xx boss defeat flags)
    ("ACH04", "Shardbearer Godrick", (9101,)),
    ("ACH05", "Shardbearer Radahn", (9130,)),
    ("ACH06", "Shardbearer Morgott", (9104,)),
    ("ACH07", "Shardbearer Rykard", (9122,)),
    ("ACH08", "Shardbearer Malenia", (9120,)),
    ("ACH09", "Shardbearer Mohg", (9112,)),
    ("ACH10", "Maliketh the Black Blade", (9116,)),
    ("ACH11", "Hoarah Loux, Warrior", (9107,)),
    ("ACH12", "Dragonlord Placidusax", (9115,)),
    ("ACH18", "Rennala, Queen of the Full Moon", (9118,)),
    ("ACH19", "Lichdragon Fortissax", (9111,)),
    ("ACH20", "Godskin Duo", (9114,)),
    ("ACH21", "Fire Giant", (9131,)),
    ("ACH22", "Dragonkin Soldier of Nokstella", (9109,)),
    ("ACH23", "Regal Ancestor Spirit", (9133,)),
    ("ACH24", "Valiant Gargoyles", (9110,)),
    ("ACH25", "Margit, the Fell Omen", (9100,)),
    ("ACH26", "Red Wolf of Radagon", (9117,)),
    ("ACH27", "Godskin Noble", (9121,)),
    ("ACH28", "Magma Wyrm Makar", (9126,)),
    ("ACH29", "Godfrey, First Elden Lord", (9105,)),
    ("ACH30", "Mohg, the Omen", (9125,)),
    ("ACH31", "Mimic Tear", (9134,)),
    ("ACH32", "Loretta, Knight of the Haligtree", (9119,)),
    ("ACH33", "Astel, Naturalborn of the Void", (9108,)),
    ("ACH34", "Leonine Misbegotten", (9180,)),
    ("ACH35", "Royal Knight Loretta", (9181,)),
    ("ACH36", "Elemer of the Briar", (9182,)),
    ("ACH37", "Ancestor Spirit", (9132,)),
    ("ACH38", "Commander Niall", (9184,)),
    # Story milestones
    ("ACH39", "Roundtable Hold", (71190, 107)),
    ("ACH41", "Erdtree Aflame", (118,)),
)

# Restored Great Rune event flags (191..196) & item IDs (0x400000BF..0x400000C4)
_RESTORED_GREAT_RUNE_FLAGS: tuple[int, ...] = (191, 192, 193, 194, 195, 196)
_RESTORED_GREAT_RUNE_ITEMS: frozenset[int] = frozenset(
    {0x400000BF, 0x400000C0, 0x400000C1, 0x400000C2, 0x400000C3, 0x400000C4}
)

# 9 Legendary Armaments (base weapon IDs = (item_id // 10000) * 10000)
_LEGENDARY_ARMAMENTS: frozenset[int] = frozenset(
    {
        0x0020A760,  # Sword of Night and Flame
        0x002F2650,  # Dark Moon Greatsword
        0x003010B0,  # Marais Executioner's Sword
        0x00305ED0,  # Golden Order Greatsword
        0x003E4180,  # Ruins Greatsword
        0x003E8FA0,  # Grafted Blade Greatsword
        0x006C5660,  # Eclipse Shotel
        0x00BA2840,  # Devourer's Scepter
        0x00F58390,  # Bolt of Gransax
    }
)

# 6 Legendary Ashen Remains
_LEGENDARY_ASHES: frozenset[int] = frozenset(
    {
        0x40030D40,  # Black Knife Tiche
        0x40032898,  # Mimic Tear Ashes
        0x40036718,  # Cleanrot Knight Finlay Ashes
        0x4003E800,  # Ancient Dragon Knight Kristoff Ashes
        0x4003EBE8,  # Redmane Knight Ogha Ashes
        0x4003EFD0,  # Lhutel the Headless
    }
)

# 7 Legendary Sorceries & Incantations
_LEGENDARY_SPELLS: frozenset[int] = frozenset(
    {
        0x40001068,  # Comet Azur
        0x40001072,  # Founding Rain of Stars
        0x4000107C,  # Stars of Ruin
        0x40001109,  # Ranni's Dark Moon
        0x400017DE,  # Flame of the Fell God
        0x40001A40,  # Elden Stars
        0x40001BB2,  # Greyoll's Roar
    }
)

# 8 Legendary Talismans
_LEGENDARY_TALISMANS: frozenset[int] = frozenset(
    {
        0x20000412,  # Erdtree's Favor +2
        0x2000041B,  # Radagon's Soreseal
        0x20000474,  # Moon of Nokstella
        0x200004C5,  # Marika's Soreseal
        0x20000BF4,  # Old Lord's Talisman
        0x20000BFE,  # Radagon Icon
        0x20000C12,  # Godfrey Icon
        0x20000FA3,  # Dragoncrest Greatshield Talisman
    }
)


@dataclass(frozen=True)
class EldenRingSlotProgress:
    slot_index: int
    name: str
    level: int
    playtime_seconds: int
    max_weapon_level: int
    great_rune_restored: bool
    unlocked_flags: frozenset[str]
    legendary_armaments: int
    legendary_ashes: int
    legendary_spells: int
    legendary_talismans: int


@dataclass(frozen=True)
class EldenRingSaveSnapshot:
    path: Path
    modified_at: datetime
    slots: tuple[EldenRingSlotProgress, ...]
    total_playtime_seconds: int


@dataclass(frozen=True)
class EldenRingSyncResult:
    files_scanned: int
    slots_parsed: int
    newly_unlocked: int
    already_unlocked: int
    playtime_seconds: float


def _check_event_flag(event_flags: bytes | memoryview, flag_id: int) -> bool:
    block = flag_id // 1000
    bst_pos = _BST_BLOCK_POS.get(block)
    if bst_pos is None:
        return False
    rem = flag_id % 1000
    byte_idx = bst_pos * 125 + (rem // 8)
    if byte_idx < 0 or byte_idx >= len(event_flags):
        return False
    bit_idx = 7 - (rem % 8)
    return bool((event_flags[byte_idx] >> bit_idx) & 1)


def _read_inventory_handles(slot: memoryview, pos: int, common_cap: int, key_cap: int) -> tuple[set[int], int]:
    handles: set[int] = set()
    common_count = struct.unpack_from("<I", slot, pos)[0]
    pos += 4
    if common_count > common_cap:
        raise ValueError(f"invalid common inventory count {common_count} > {common_cap}")
    for _ in range(common_cap):
        gh, qty, _acq = struct.unpack_from("<III", slot, pos)
        pos += 12
        if qty > 0 and gh != 0:
            handles.add(gh)
    key_count = struct.unpack_from("<I", slot, pos)[0]
    pos += 4
    if key_count > key_cap:
        raise ValueError(f"invalid key inventory count {key_count} > {key_cap}")
    for _ in range(key_cap):
        gh, qty, _acq = struct.unpack_from("<III", slot, pos)
        pos += 12
        if qty > 0 and gh != 0:
            handles.add(gh)
    pos += 8  # equip_index_counter, acquisition_index_counter
    return handles, pos


def _parse_character_slot(
    slot: memoryview,
    *,
    slot_index: int,
    profile_playtime_seconds: int,
) -> EldenRingSlotProgress | None:
    if len(slot) < _SLOT_SIZE:
        return None
    version = struct.unpack_from("<I", slot, 0)[0]
    if version == 0:
        return None

    pos = 0x20  # version(4) + map_id(4) + unk(8) + unk(16)
    gaitem_count = 0x13FE if version <= 81 else 0x1400
    gaitem_weapons: dict[int, int] = {}
    for _ in range(gaitem_count):
        handle, item_id = struct.unpack_from("<II", slot, pos)
        pos += 8
        top = handle & 0xF0000000
        if handle != 0 and top != 0xC0000000:
            pos += 8
        if handle != 0 and top == 0x80000000:
            pos += 5
            gaitem_weapons[handle] = item_id

    # PlayerGameData (0x1B0 bytes)
    pgd_start = pos
    level = struct.unpack_from("<I", slot, pgd_start + 0x60)[0]
    raw_name = bytes(slot[pgd_start + 0x94 : pgd_start + 0x94 + 32])
    name = raw_name.decode("utf-16-le", errors="ignore").split("\x00", 1)[0].strip()
    mm_weapon_lvl = int(slot[pgd_start + 0xDA])
    great_rune_on = bool(slot[pgd_start + 0xF7])
    pos += 0x1B0

    # SPEffects (13*16) + EquippedIndex (88) + ActiveWeaponSlots (28) + EquippedItemIDs (88) + EquippedHandles (88)
    pos += 13 * 16 + 88 + 28 + 88 + 88

    # Held Inventory
    held_handles, pos = _read_inventory_handles(slot, pos, 0xA80, 0x180)

    # EquippedSpells (116) + EquippedItems (140) + EquippedGestures (24)
    pos += 116 + 140 + 24

    # AcquiredProjectiles
    proj_count = struct.unpack_from("<I", slot, pos)[0]
    if proj_count > 4096:
        raise ValueError(f"unreasonable projectile count {proj_count}")
    pos += 4 + proj_count * 8

    # EquippedArmamentsAndItems (156) + EquippedPhysics (12)
    pos += 156 + 12

    # FaceData (0x12F bytes; magic 'FACE' or zeroes at +4)
    face_magic = bytes(slot[pos + 4 : pos + 8])
    if face_magic not in (b"FACE", b"\x00\x00\x00\x00"):
        raise ValueError(f"unexpected FaceData magic {face_magic!r}")
    pos += 0x12F

    # Storage Box Inventory
    storage_handles, pos = _read_inventory_handles(slot, pos, 0x780, 0x80)

    # Gestures (256)
    pos += 256

    # Unlocked Regions
    reg_count = struct.unpack_from("<I", slot, pos)[0]
    if reg_count > 8192:
        raise ValueError(f"unreasonable region count {reg_count}")
    pos += 4 + reg_count * 4

    # RideGameData (40) + control_byte (1) + BloodStain (68) + 2*u32 (8)
    pos += 40
    if slot[pos] not in (0, 1):
        raise ValueError(f"unexpected control byte {slot[pos]}")
    pos += 1 + 68 + 8

    # MenuSaveLoad
    menu_size = struct.unpack_from("<I", slot, pos + 4)[0]
    if menu_size > 262144:
        raise ValueError(f"unreasonable MenuSaveLoad size {menu_size}")
    pos += 8 + menu_size

    # TrophyEquipData (52) + GaitemGameData (8 + 7000*16)
    pos += 52 + 8 + 7000 * 16

    # TutorialData
    tut_size = struct.unpack_from("<I", slot, pos + 4)[0]
    if tut_size > 262144:
        raise ValueError(f"unreasonable TutorialData size {tut_size}")
    pos += 8 + tut_size

    # PreEventFlagsScalars (29 bytes)
    if pos + 29 + _EVENT_FLAGS_LEN + 1 > len(slot):
        raise ValueError("slot truncated before EventFlags")
    ctype_online = struct.unpack_from("<I", slot, pos + 12)[0]
    not_alone = slot[pos + 20]
    if ctype_online not in (0, 8) or not_alone not in (0, 1):
        raise ValueError(f"PreEventFlagsScalars check failed ({ctype_online}, {not_alone})")
    pos += 29

    event_flags = slot[pos : pos + _EVENT_FLAGS_LEN]
    if slot[pos + _EVENT_FLAGS_LEN] != 0:
        raise ValueError("EventFlags terminator was non-zero")

    # Decode owned items across held inventory + storage box
    owned_weapons_base: set[int] = set()
    owned_items: set[int] = set()
    owned_talismans: set[int] = set()
    max_upgrade_seen = mm_weapon_lvl

    for gh in held_handles | storage_handles:
        top = gh & 0xF0000000
        if top == 0x80000000:
            wid = gaitem_weapons.get(gh)
            if wid is not None and wid != 0xFFFFFFFF:
                owned_weapons_base.add((wid // 10000) * 10000)
                upg = wid % 100
                if upg <= 25 and upg > max_upgrade_seen:
                    max_upgrade_seen = upg
        elif top == 0xA0000000:
            owned_talismans.add((gh & 0x0FFFFFFF) | 0x20000000)
        elif top == 0xB0000000:
            owned_items.add((gh & 0x0FFFFFFF) | 0x40000000)

    # Evaluate event flags
    unlocked: set[str] = set()
    for ach_key, _title, flag_ids in _BOSS_AND_STORY_FLAGS:
        if any(_check_event_flag(event_flags, fid) for fid in flag_ids):
            unlocked.add(ach_key)

    great_rune_restored = (
        great_rune_on
        or bool(owned_items & _RESTORED_GREAT_RUNE_ITEMS)
        or any(_check_event_flag(event_flags, fid) for fid in _RESTORED_GREAT_RUNE_FLAGS)
    )
    if great_rune_restored:
        unlocked.add("ACH40")

    leg_arm = len(owned_weapons_base & _LEGENDARY_ARMAMENTS)
    leg_ash = len(owned_items & _LEGENDARY_ASHES)
    leg_spl = len(owned_items & _LEGENDARY_SPELLS)
    leg_tal = len(owned_talismans & _LEGENDARY_TALISMANS)
    if max_upgrade_seen >= 25:
        unlocked.add("ACH13")
    if leg_arm >= len(_LEGENDARY_ARMAMENTS):
        unlocked.add("ACH14")
    if leg_ash >= len(_LEGENDARY_ASHES):
        unlocked.add("ACH15")
    if leg_spl >= len(_LEGENDARY_SPELLS):
        unlocked.add("ACH16")
    if leg_tal >= len(_LEGENDARY_TALISMANS):
        unlocked.add("ACH17")

    return EldenRingSlotProgress(
        slot_index=slot_index,
        name=name or f"Slot {slot_index + 1}",
        level=int(level),
        playtime_seconds=max(0, int(profile_playtime_seconds)),
        max_weapon_level=min(25, max(0, int(max_upgrade_seen))),
        great_rune_restored=great_rune_restored,
        unlocked_flags=frozenset(unlocked),
        legendary_armaments=leg_arm,
        legendary_ashes=leg_ash,
        legendary_spells=leg_spl,
        legendary_talismans=leg_tal,
    )


def parse_elden_ring_save(path: str | Path) -> EldenRingSaveSnapshot | None:
    """Parse an Elden Ring ``ER0000.sl2`` or Seamless Co-op ``ER0000.co2`` file strictly read-only."""
    p = Path(path)
    try:
        st = p.stat()
        if not p.is_file() or st.st_size < _UD10_DATA_OFFSET + 0x4000 or st.st_size > _MAX_SAVE_BYTES:
            return None
        raw = p.read_bytes()
    except OSError:
        return None
    if raw[:4] != _BND4_MAGIC:
        return None

    mv = memoryview(raw)
    ud10 = mv[_UD10_DATA_OFFSET : _UD10_DATA_OFFSET + 0x60000]
    active_flags = [int(ud10[_UD10_ACTIVE_OFFSET + i]) for i in range(10)]

    slots: list[EldenRingSlotProgress] = []
    total_secs = 0
    for i in range(10):
        slot_start = _SLOT_DATA_OFFSET + i * _SLOT_STRIDE
        if slot_start + _SLOT_SIZE > len(raw):
            break
        poff = _UD10_PROFILES_OFFSET + i * _UD10_PROFILE_STRIDE
        _plvl, psecs = struct.unpack_from("<II", ud10, poff + 0x22)
        if not active_flags[i] and struct.unpack_from("<I", mv, slot_start)[0] == 0:
            continue
        try:
            parsed = _parse_character_slot(
                mv[slot_start : slot_start + _SLOT_SIZE],
                slot_index=i,
                profile_playtime_seconds=int(psecs),
            )
        except (ValueError, struct.error):
            continue
        if parsed is not None:
            slots.append(parsed)
            total_secs += parsed.playtime_seconds

    modified_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    return EldenRingSaveSnapshot(
        path=p,
        modified_at=modified_at,
        slots=tuple(slots),
        total_playtime_seconds=total_secs,
    )


def discover_elden_ring_save_files(search_roots: Sequence[Path] | None = None) -> list[Path]:
    """Locate ``ER0000.sl2`` and Seamless Co-op ``ER0000.co2`` files under ``%APPDATA%\\EldenRing``."""
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        appdata = os.environ.get("APPDATA")
        if appdata:
            er_dir = Path(appdata) / "EldenRing"
            if er_dir.is_dir():
                roots.append(er_dir)

    found: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            candidates = list(root.glob("ER0000.sl2")) + list(root.glob("ER0000.co2"))
            for sub in root.iterdir():
                if sub.is_dir():
                    for name in ("ER0000.sl2", "ER0000.co2"):
                        cand = sub / name
                        if cand.is_file():
                            candidates.append(cand)
        except OSError:
            continue
        for cand in candidates:
            try:
                key = str(cand.resolve()).casefold()
            except OSError:
                key = str(cand).casefold()
            if key not in seen:
                seen.add(key)
                found.append(cand)
    return sorted(found)


def snapshots_to_achievements(
    snapshots: Iterable[EldenRingSaveSnapshot],
) -> tuple[list[ImportedAchievement], float]:
    """Convert one or more parsed Elden Ring save snapshots into achievement records + total playtime."""
    snaps = [s for s in snapshots if s.slots]
    if not snaps:
        return [], 0.0

    unlocked_keys: set[str] = set()
    max_arm = 0
    max_ash = 0
    max_spl = 0
    max_tal = 0
    max_wep = 0
    latest_mtime = max(s.modified_at for s in snaps)

    # Sum unique save playtimes across files (vanilla .sl2 + seamless .co2 are separate characters)
    total_playtime_secs = float(sum(s.total_playtime_seconds for s in snaps))

    for snap in snaps:
        for slot in snap.slots:
            unlocked_keys.update(slot.unlocked_flags)
            max_arm = max(max_arm, slot.legendary_armaments)
            max_ash = max(max_ash, slot.legendary_ashes)
            max_spl = max(max_spl, slot.legendary_spells)
            max_tal = max(max_tal, slot.legendary_talismans)
            max_wep = max(max_wep, slot.max_weapon_level)

    items: list[ImportedAchievement] = []

    # 1. All 30 boss + 3 ending + 2 story event-flag achievements + Great Rune
    for key, title, _flags in _BOSS_AND_STORY_FLAGS:
        ach = key in unlocked_keys
        items.append(
            ImportedAchievement(
                key=key,
                title=title,
                description=None,
                achieved=ach,
                unlocked_at=latest_mtime if ach else None,
                platform="local",
            )
        )
    gr_ach = "ACH40" in unlocked_keys
    items.append(
        ImportedAchievement(
            key="ACH40",
            title="Great Rune",
            description=None,
            achieved=gr_ach,
            unlocked_at=latest_mtime if gr_ach else None,
            platform="local",
        )
    )

    # 2. Progress-bar achievements (Weapon upgrade + 4 Legendary collections)
    for key, title, cur, target, unit in (
        ("ACH13", "God-Slaying Armament", max_wep, 25, "upgrade level"),
        ("ACH14", "Legendary Armaments", max_arm, len(_LEGENDARY_ARMAMENTS), "armaments"),
        ("ACH15", "Legendary Ashen Remains", max_ash, len(_LEGENDARY_ASHES), "ashes"),
        ("ACH16", "Legendary Sorceries and Incantations", max_spl, len(_LEGENDARY_SPELLS), "spells"),
        ("ACH17", "Legendary Talismans", max_tal, len(_LEGENDARY_TALISMANS), "talismans"),
    ):
        ach = (key in unlocked_keys) or (cur >= target)
        items.append(
            ImportedAchievement(
                key=key,
                title=title,
                description=None,
                achieved=ach,
                unlocked_at=latest_mtime if ach else None,
                platform="local",
                progress_current=float(min(cur, target)),
                progress_target=float(target),
                progress_unit=unit,
            )
        )

    return items, total_playtime_secs


def _enrich_from_game_catalog(
    conn: sqlite3.Connection,
    game_id: int,
    items: list[ImportedAchievement],
) -> list[ImportedAchievement]:
    """Copy titles/descriptions/grades/icons from existing Steam/PSN catalog entries for ``ELDEN RING``."""
    by_key: dict[str, sqlite3.Row] = {}
    for row in conn.execute(
        """
        SELECT key, title, description, grade, icon_url, icon_locked_url,
               is_hidden, rarity_percent, group_id, group_name, is_dlc
        FROM achievements
        WHERE game_id = ? AND source = 'platform_import'
        """,
        (game_id,),
    ):
        by_key[str(row["key"]).upper()] = row
    if not by_key:
        return items

    out: list[ImportedAchievement] = []
    for it in items:
        match = by_key.get(it.key.upper())
        if match is None:
            out.append(it)
            continue
        out.append(
            ImportedAchievement(
                key=it.key,
                title=str(match["title"]) if match["title"] else it.title,
                description=match["description"] if match["description"] else it.description,
                achieved=it.achieved,
                unlocked_at=it.unlocked_at,
                platform=it.platform,
                grade=match["grade"] or it.grade,
                icon_url=match["icon_url"] or it.icon_url,
                icon_locked_url=match["icon_locked_url"] or it.icon_locked_url,
                is_hidden=bool(match["is_hidden"]),
                rarity_percent=match["rarity_percent"],
                progress_current=it.progress_current,
                progress_target=it.progress_target,
                progress_unit=it.progress_unit,
                group_id=match["group_id"],
                group_name=match["group_name"],
                is_dlc=bool(match["is_dlc"]),
            )
        )
    return out


def find_elden_ring_game_id(conn: sqlite3.Connection) -> int | None:
    """Locate the registered ``ELDEN RING`` (base game, AppID 1245620) — never Nightreign."""
    by_ext = find_game_by_external_id(conn, "steam", ELDEN_RING_STEAM_APPID)
    if by_ext is not None:
        return by_ext.id
    by_name = find_game_loose(conn, "ELDEN RING")
    if by_name is not None and "nightreign" not in by_name.name.lower():
        return by_name.id
    return None


def sync_elden_ring_saves(
    conn: sqlite3.Connection,
    *,
    save_files: Sequence[Path] | None = None,
    search_roots: Sequence[Path] | None = None,
    game_id: int | None = None,
    clock: Clock = utc_now,
) -> EldenRingSyncResult | None:
    """Parse local ``ER0000.sl2`` / ``ER0000.co2`` saves and sync unlocks, progress bars, and playtime."""
    gid = game_id if game_id is not None else find_elden_ring_game_id(conn)
    if gid is None:
        return None
    paths = list(save_files) if save_files is not None else discover_elden_ring_save_files(search_roots)
    if not paths:
        return EldenRingSyncResult(0, 0, 0, 0, 0.0)

    snaps: list[EldenRingSaveSnapshot] = []
    for p in paths:
        snap = parse_elden_ring_save(p)
        if snap is not None and snap.slots:
            snaps.append(snap)
    if not snaps:
        return EldenRingSyncResult(len(paths), 0, 0, 0, 0.0)

    items, total_secs = snapshots_to_achievements(snaps)
    # Only record items that either are unlocked OR carry a live progress bar (> 0)
    # so we don't spam locked connector duplicates on top of locked Steam catalog rows.
    active_items = [
        it
        for it in items
        if it.achieved or (it.progress_current is not None and it.progress_current > 0)
    ]
    newly = already = 0
    if active_items:
        enriched = _enrich_from_game_catalog(conn, gid, active_items)
        summary: ImportRecordSummary = record_imported_achievements(
            conn,
            game_id=gid,
            items=enriched,
            source="game_connector",
            origin="connector",
            verification_level="connector_reported",
            adapter_id="elden_ring_save",
            clock=clock,
        )
        newly = summary.newly_unlocked
        already = summary.already_unlocked
        # Also mirror any progress bar counters onto matching Steam/PSN catalog rows so progress bars show everywhere
        for it in active_items:
            if it.progress_current is not None and it.progress_target is not None:
                conn.execute(
                    """
                    UPDATE achievements
                    SET progress_current = CASE
                            WHEN progress_current IS NULL OR ? > progress_current THEN ?
                            ELSE progress_current
                        END,
                        progress_target = COALESCE(progress_target, ?),
                        progress_unit = COALESCE(progress_unit, ?)
                    WHERE game_id = ? AND upper(key) = ?
                    """,
                    (it.progress_current, it.progress_current, it.progress_target, it.progress_unit, gid, it.key.upper()),
                )
        # Mirror fresh post-run unlocks into active Replay Runs (safeguarded against old saves)
        try:
            from .runs import record_active_run_unlocks_by_keys

            fresh = [
                (it.key, to_iso(it.unlocked_at) if it.unlocked_at is not None else None)
                for it in active_items
                if it.achieved
            ]
            record_active_run_unlocks_by_keys(
                conn,
                gid,
                fresh,
                has_per_item_timestamps=False,
                clock=clock,
            )
        except sqlite3.Error:
            pass
        sync_derived_platinums(conn, clock=clock)

    if total_secs > 0:
        upsert_monotonic_platform_playtime(conn, gid, "save", total_secs, clock=clock)

    return EldenRingSyncResult(
        files_scanned=len(paths),
        slots_parsed=sum(len(s.slots) for s in snaps),
        newly_unlocked=newly,
        already_unlocked=already,
        playtime_seconds=total_secs,
    )
