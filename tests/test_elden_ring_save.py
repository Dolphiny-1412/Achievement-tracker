"""Tests for the read-only Elden Ring .sl2 / .co2 (Seamless Co-op) save parser."""

from __future__ import annotations

import struct
from datetime import datetime, timezone
from pathlib import Path

from achievement_tracker.db import open_database, transaction
from achievement_tracker.elden_ring_save import (
    ELDEN_RING_STEAM_APPID,
    _BST_BLOCK_POS,
    _EVENT_FLAGS_LEN,
    _LEGENDARY_ARMAMENTS,
    _LEGENDARY_ASHES,
    _LEGENDARY_SPELLS,
    _LEGENDARY_TALISMANS,
    _SLOT_DATA_OFFSET,
    _SLOT_SIZE,
    _SLOT_STRIDE,
    _UD10_ACTIVE_OFFSET,
    _UD10_DATA_OFFSET,
    _UD10_PROFILE_STRIDE,
    _UD10_PROFILES_OFFSET,
    parse_elden_ring_save,
    sync_elden_ring_saves,
)
from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.registry import add_game, set_external_id
from achievement_tracker.unlocks import record_imported_achievements


def _set_event_flag(buf: bytearray, flag_id: int) -> None:
    block = flag_id // 1000
    bst_pos = _BST_BLOCK_POS[block]
    rem = flag_id % 1000
    byte_idx = bst_pos * 125 + (rem // 8)
    bit_idx = 7 - (rem % 8)
    buf[byte_idx] |= 1 << bit_idx


def _build_synthetic_er_save(
    path: Path,
    *,
    slots: list[dict],
) -> Path:
    """Build a valid minimal Elden Ring BND4 .sl2/.co2 file for unit testing."""
    total_size = _UD10_DATA_OFFSET + 0x60000
    raw = bytearray(total_size)
    raw[0:4] = b"BND4"

    for sidx, cfg in enumerate(slots):
        # Mark active + profile playtime in USER_DATA10
        raw[_UD10_DATA_OFFSET + _UD10_ACTIVE_OFFSET + sidx] = 1
        poff = _UD10_DATA_OFFSET + _UD10_PROFILES_OFFSET + sidx * _UD10_PROFILE_STRIDE
        name_bytes = cfg["name"].encode("utf-16-le")[:30]
        raw[poff : poff + len(name_bytes)] = name_bytes
        struct.pack_into("<II", raw, poff + 0x22, cfg.get("level", 50), cfg.get("playtime_seconds", 0))

        # Build sequential character slot
        slot = bytearray(_SLOT_SIZE)
        pos = 0
        version = cfg.get("version", 252)
        struct.pack_into("<I", slot, pos, version)
        pos += 0x20

        weapons = cfg.get("weapons", [])  # list of raw weapon item_ids (with optional upgrade)
        gaitem_count = 0x13FE if version <= 81 else 0x1400
        weapon_handles: list[int] = []
        for idx in range(gaitem_count):
            if idx < len(weapons):
                handle = 0x80000001 + idx
                weapon_handles.append(handle)
                struct.pack_into("<II", slot, pos, handle, weapons[idx])
                pos += 8 + 8 + 5  # unk0x10, unk0x14, gem_handle(4), unk0x1c(1)
            else:
                pos += 8

        # PlayerGameData (0x1B0)
        pgd = pos
        struct.pack_into("<I", slot, pgd + 0x60, cfg.get("level", 50))
        slot[pgd + 0x94 : pgd + 0x94 + len(name_bytes)] = name_bytes
        slot[pgd + 0xDA] = cfg.get("mm_weapon_level", 0)
        slot[pgd + 0xF7] = 1 if cfg.get("great_rune_on") else 0
        pos += 0x1B0

        # SPEffects + Equipped tables
        pos += 13 * 16 + 88 + 28 + 88 + 88

        # Held inventory
        held_handles = list(weapon_handles)
        for tid in cfg.get("talismans", []):
            held_handles.append((tid & 0x0FFFFFFF) | 0xA0000000)
        for iid in cfg.get("items", []):
            held_handles.append((iid & 0x0FFFFFFF) | 0xB0000000)
        struct.pack_into("<I", slot, pos, len(held_handles))
        pos += 4
        for i in range(0xA80):
            if i < len(held_handles):
                struct.pack_into("<III", slot, pos, held_handles[i], 1, i + 1)
            pos += 12
        struct.pack_into("<I", slot, pos, 0)
        pos += 4 + 0x180 * 12 + 8

        # EquippedSpells + EquippedItems + EquippedGestures + Projectiles(0) + EquippedArmaments + Physics
        pos += 116 + 140 + 24 + 4 + 156 + 12

        # FaceData (0x12F)
        slot[pos + 4 : pos + 8] = b"FACE"
        pos += 0x12F

        # Storage Box Inventory
        storage_handles = []
        for iid in cfg.get("storage_items", []):
            storage_handles.append((iid & 0x0FFFFFFF) | 0xB0000000)
        struct.pack_into("<I", slot, pos, len(storage_handles))
        pos += 4
        for i in range(0x780):
            if i < len(storage_handles):
                struct.pack_into("<III", slot, pos, storage_handles[i], 1, i + 1)
            pos += 12
        struct.pack_into("<I", slot, pos, 0)
        pos += 4 + 0x80 * 12 + 8

        # Gestures + Regions(0) + RideGameData + ctrl(0) + BloodStain + 2*u32 + MenuSaveLoad(0) + Trophy(52) + GaitemGameData + TutorialData(0)
        pos += 256 + 4 + 40 + 1 + 68 + 8 + 8 + 52 + (8 + 7000 * 16) + 8

        # PreEventFlagsScalars (29 bytes): character_type_online=8 at +12, not_alone=0 at +20
        struct.pack_into("<I", slot, pos + 12, 8)
        slot[pos + 20] = 0
        pos += 29

        # EventFlags (0x1BF99F) + terminator(0)
        ef = bytearray(_EVENT_FLAGS_LEN)
        for fid in cfg.get("flags", []):
            _set_event_flag(ef, fid)
        slot[pos : pos + _EVENT_FLAGS_LEN] = ef
        slot[pos + _EVENT_FLAGS_LEN] = 0

        slot_off = _SLOT_DATA_OFFSET + sidx * _SLOT_STRIDE
        raw[slot_off : slot_off + _SLOT_SIZE] = slot

    path.write_bytes(raw)
    return path


def test_parse_and_sync_elden_ring_sl2_and_co2(tmp_path: Path) -> None:
    """Reads .sl2 & Seamless Co-op .co2 saves, unlocks bosses/milestones, updates progress bars & monotonic playtime."""
    t0 = datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc)
    sl2 = _build_synthetic_er_save(
        tmp_path / "ER0000.sl2",
        slots=[
            {
                "name": "Tarnished",
                "level": 120,
                "playtime_seconds": 7200,  # 2h
                "mm_weapon_level": 25,  # ACH13 God-Slaying Armament
                "flags": [9100, 9101, 9120, 71190, 118, 21],  # Margit, Godrick, Malenia, Roundtable, Erdtree Aflame, Age of Stars
                # 4 Legendary Armaments (with upgrade offsets like +10!) -> progress 4/9
                "weapons": [w + 10 for w in sorted(_LEGENDARY_ARMAMENTS)[:4]],
                # All 8 Legendary Talismans -> ACH17 unlocked (8/8)
                "talismans": list(_LEGENDARY_TALISMANS),
                # Restored Godrick Great Rune -> ACH40 unlocked + 3 Legendary Spells in held, 4 in storage -> 7/7 ACH16!
                "items": [0x400000BF, *sorted(_LEGENDARY_SPELLS)[:3]],
                "storage_items": list(sorted(_LEGENDARY_SPELLS)[3:]),
            }
        ],
    )
    co2 = _build_synthetic_er_save(
        tmp_path / "ER0000.co2",
        slots=[
            {
                "name": "CoopHero",
                "level": 60,
                "playtime_seconds": 3600,  # 1h
                "flags": [9130],  # Starscourge Radahn
                "items": list(sorted(_LEGENDARY_ASHES)[:2]),  # 2/6 Legendary Ashes progress bar
            }
        ],
    )

    snap_sl2 = parse_elden_ring_save(sl2)
    assert snap_sl2 is not None and len(snap_sl2.slots) == 1
    s0 = snap_sl2.slots[0]
    assert s0.name == "Tarnished" and s0.playtime_seconds == 7200
    assert {"ACH02", "ACH04", "ACH08", "ACH13", "ACH16", "ACH17", "ACH25", "ACH39", "ACH40", "ACH41"} <= s0.unlocked_flags
    assert s0.legendary_armaments == 4
    assert s0.legendary_spells == 7
    assert s0.legendary_talismans == 8

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        with transaction(conn):
            er_id = add_game(conn, "ELDEN RING", clock=lambda: t0)
            set_external_id(conn, er_id, "steam", ELDEN_RING_STEAM_APPID, clock=lambda: t0)
            nr_id = add_game(conn, "ELDEN RING NIGHTREIGN", clock=lambda: t0)
            set_external_id(conn, nr_id, "steam", "2622380", clock=lambda: t0)

        # Seed Steam locked catalog rows on ELDEN RING
        record_imported_achievements(
            conn,
            game_id=er_id,
            items=[
                ImportedAchievement("ACH04", "Shardbearer Godrick", "Defeated Shardbearer Godrick", False, None, platform="steam"),
                ImportedAchievement("ACH05", "Shardbearer Radahn", "Defeated Shardbearer Radahn", False, None, platform="steam"),
                ImportedAchievement("ACH14", "Legendary Armaments", "Acquired all legendary armaments", False, None, platform="steam"),
                ImportedAchievement("ACH15", "Legendary Ashen Remains", "Acquired all legendary ashen remains", False, None, platform="steam"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
            clock=lambda: t0,
        )

        res = sync_elden_ring_saves(conn, save_files=[sl2, co2], clock=lambda: t0)
        assert res is not None
        assert res.files_scanned == 2
        assert res.slots_parsed == 2
        assert res.newly_unlocked == 11  # 10 from .sl2 + Radahn from .co2
        assert res.playtime_seconds == 10800.0  # 2h + 1h

        # Progress bars mirrored onto Steam catalog rows!
        arm_row = conn.execute(
            "SELECT progress_current, progress_target FROM achievements WHERE game_id=? AND source='platform_import' AND key='ACH14'",
            (er_id,),
        ).fetchone()
        assert arm_row is not None and arm_row["progress_current"] == 4.0 and arm_row["progress_target"] == 9.0

        ash_row = conn.execute(
            "SELECT progress_current, progress_target FROM achievements WHERE game_id=? AND source='platform_import' AND key='ACH15'",
            (er_id,),
        ).fetchone()
        assert ash_row is not None and ash_row["progress_current"] == 2.0 and ash_row["progress_target"] == 6.0

        # Monotonic save playtime seeded (10800s = 3h) and Nightreign untouched!
        pt = conn.execute(
            "SELECT playtime_seconds FROM game_platform_playtime WHERE game_id=? AND platform='save'",
            (er_id,),
        ).fetchone()
        assert pt is not None and float(pt["playtime_seconds"]) == 10800.0
        assert conn.execute("SELECT COUNT(*) FROM achievements WHERE game_id=?", (nr_id,)).fetchone()[0] == 0
    finally:
        conn.close()
