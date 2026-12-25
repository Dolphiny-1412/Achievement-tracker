"""Pure-Python read-only save-file achievement readers for popular offline/standalone PC games.

Supported games (all 100% unencrypted plain XML/JSON — zero DRM bypass, zero
proprietary decryption keys, zero process handles):
* **Stardew Valley** (Steam ``413150``): ``%APPDATA%\\StardewValley\\Saves\\<Farm>\\<Farm>`` (XML)
* **Vampire Survivors** (Steam ``1794680``): ``%APPDATA%\\Vampire_Survivors\\saves\\SaveData.sav`` (JSON)
* **Cuphead** (Steam ``268910``): ``%APPDATA%\\Cuphead\\cuphead_player_data_v1_slot_*.sav`` (JSON)
* **Celeste** (Steam ``504230``): ``<install_dir>\\Saves\\*.celeste`` (XML)
* **Minecraft: Java Edition**: ``%APPDATA%\\.minecraft\\saves\\*\\advancements\\*.json`` (JSON)
* **Balatro** (Steam ``2379780``): ``%APPDATA%\\Balatro\\*\\profile.jkr`` (raw-DEFLATE Lua table)
* **Undertale** (Steam ``391540``): ``%LOCALAPPDATA%\\UNDERTALE\\undertale.ini`` (INI)
* **Subnautica** (Steam ``264710``): ``SavedGames\\slot*\\gameinfo.json`` (JSON)
* **Risk of Rain 2** (Steam ``632360``): ``UserProfiles\\*.xml`` (XML)
* **Slay the Spire** (Steam ``646570``): ``preferences\\STSAchievements`` (JSON)
* **Brotato** (Steam ``1942280``): ``%APPDATA%\\Brotato\\*\\save.json`` (JSON)

Every unlock is recorded with honest ``source='game_connector'``,
``origin='connector'``, ``verification_level='connector_reported'`` provenance,
enriched with any existing Steam/PSN catalog metadata, mirrored into active
Replay Runs, and feeds monotonic save playtime.
"""

from __future__ import annotations

import base64
import configparser
import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .playtime import upsert_monotonic_platform_playtime
from .plugins import ImportedAchievement
from .registry import find_game_by_external_id, find_game_loose
from .timeutil import Clock, to_iso, utc_now
from .unlocks import record_imported_achievements, sync_derived_platinums

_MAX_SAVE_FILE_BYTES = 16 * 1024 * 1024
_XXE_GUARD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

# Stardew Valley official <achievements><int>ID</int> -> (Steam API key, Title)
_STARDEW_ACH_MAP: dict[int, tuple[str, str]] = {
    0: ("Achievement_Greenhorn", "Greenhorn"),
    1: ("Achievement_Cowpoke", "Cowpoke"),
    2: ("Achievement_Homesteader", "Homesteader"),
    3: ("Achievement_Millionaire", "Millionaire"),
    4: ("Achievement_Legend", "Legend"),
    5: ("Achievement_CompleteCollection", "A Complete Collection"),
    6: ("Achievement_NewFriend", "A New Friend"),
    7: ("Achievement_BestFriends", "Best Friends"),
    9: ("Achievement_TheBelovedFarmer", "The Beloved Farmer"),
    11: ("Achievement_Cliques", "Cliques"),
    12: ("Achievement_Networking", "Networking"),
    13: ("Achievement_Popular", "Popular"),
    15: ("Achievement_Cook", "Cook"),
    16: ("Achievement_SousChef", "Sous Chef"),
    17: ("Achievement_GourmetChef", "Gourmet Chef"),
    18: ("Achievement_MovingUp", "Moving Up"),
    19: ("Achievement_LivingLarge", "Living Large"),
    20: ("Achievement_DIY", "D.I.Y."),
    21: ("Achievement_Artisan", "Artisan"),
    22: ("Achievement_CraftMaster", "Craft Master"),
    24: ("Achievement_Fisherman", "Fisherman"),
    25: ("Achievement_OlMariner", "Ol' Mariner"),
    26: ("Achievement_MasterAngler", "Master Angler"),
    27: ("Achievement_MotherCatch", "Mother Catch"),
    28: ("Achievement_TreasureTrove", "Treasure Trove"),
    29: ("Achievement_Gofer", "Gofer"),
    30: ("Achievement_BigHelp", "A Big Help"),
    31: ("Achievement_Polyculture", "Polyculture"),
    32: ("Achievement_Monoculture", "Monoculture"),
    34: ("Achievement_FullShipment", "Full Shipment"),
    35: ("Achievement_PrairieKing", "Prairie King"),
    36: ("Achievement_FectorsChallenge", "Fector's Challenge"),
    37: ("Achievement_JojaCoMemberOfTheYear", "Joja Co. Member Of The Year"),
    38: ("Achievement_LocalLegend", "Local Legend"),
    39: ("Achievement_MysteryOfTheStardrops", "Mystery Of The Stardrops"),
    40: ("Achievement_FullHouse", "Full House"),
    41: ("Achievement_SingularTalent", "Singular Talent"),
    42: ("Achievement_MasterOfTheFiveWays", "Master Of The Five Ways"),
    43: ("Achievement_ProtectorOfTheValley", "Protector Of The Valley"),
    44: ("Achievement_DangerInTheDeep", "Danger In The Deep"),
    45: ("Achievement_InfinitePower", "Infinite Power"),
    46: ("Achievement_Perfection", "Perfection"),
    47: ("Achievement_GoodNeighbors", "Good Neighbors"),
    48: ("Achievement_WellRead", "Well-Read"),
    49: ("Achievement_TwoThumbsUp", "Two Thumbs Up"),
    50: ("Achievement_BlueRibbon", "Blue Ribbon"),
    51: ("Achievement_AnUnforgettableSoup", "An Unforgettable Soup"),
    52: ("Achievement_A_Distant_Shore", "A Distant Shore"),
}


@dataclass(frozen=True)
class GameSaveSyncResult:
    game_key: str
    game_id: int
    files_scanned: int
    newly_unlocked: int
    already_unlocked: int
    playtime_seconds: float


def _safe_xml_root(path: Path) -> ET.Element | None:
    try:
        st = path.stat()
        if not path.is_file() or st.st_size == 0 or st.st_size > _MAX_SAVE_FILE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if _XXE_GUARD_RE.search(raw[:4096]):
        return None
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        return None


def _safe_json_obj(path: Path) -> dict[str, Any] | None:
    try:
        st = path.stat()
        if not path.is_file() or st.st_size == 0 or st.st_size > _MAX_SAVE_FILE_BYTES:
            return None
        doc = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def _norm_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _enrich_and_record(
    conn: sqlite3.Connection,
    *,
    game_id: int,
    adapter_id: str,
    items: list[ImportedAchievement],
    playtime_seconds: float,
    clock: Clock,
) -> tuple[int, int]:
    """Enrich save-derived items against the game's existing Steam/PSN catalog and record them."""
    if playtime_seconds > 0:
        upsert_monotonic_platform_playtime(conn, game_id, "save", playtime_seconds, clock=clock)
    active = [
        it
        for it in items
        if it.achieved or (it.progress_current is not None and it.progress_current > 0)
    ]
    if not active:
        return 0, 0

    by_key: dict[str, sqlite3.Row] = {}
    by_title: dict[str, sqlite3.Row] = {}
    for row in conn.execute(
        """
        SELECT key, title, description, grade, icon_url, icon_locked_url,
               is_hidden, rarity_percent, group_id, group_name, is_dlc
        FROM achievements
        WHERE game_id = ? AND source = 'platform_import'
        """,
        (game_id,),
    ):
        by_key[_norm_key(str(row["key"]))] = row
        if row["title"]:
            by_title[_norm_key(str(row["title"]))] = row

    enriched: list[ImportedAchievement] = []
    for it in active:
        m = by_key.get(_norm_key(it.key)) or by_title.get(_norm_key(it.title))
        if m is None:
            enriched.append(it)
            continue
        enriched.append(
            ImportedAchievement(
                key=str(m["key"]),
                title=str(m["title"]) if m["title"] else it.title,
                description=m["description"] if m["description"] else it.description,
                achieved=it.achieved,
                unlocked_at=it.unlocked_at,
                platform="local",
                grade=m["grade"] or it.grade,
                icon_url=m["icon_url"] or it.icon_url,
                icon_locked_url=m["icon_locked_url"] or it.icon_locked_url,
                is_hidden=bool(m["is_hidden"]),
                rarity_percent=m["rarity_percent"],
                progress_current=it.progress_current,
                progress_target=it.progress_target,
                progress_unit=it.progress_unit,
                group_id=m["group_id"],
                group_name=m["group_name"],
                is_dlc=bool(m["is_dlc"]),
            )
        )

    summary = record_imported_achievements(
        conn,
        game_id=game_id,
        items=enriched,
        source="game_connector",
        origin="connector",
        verification_level="connector_reported",
        adapter_id=adapter_id,
        clock=clock,
    )
    for it in enriched:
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
                (
                    it.progress_current,
                    it.progress_current,
                    it.progress_target,
                    it.progress_unit,
                    game_id,
                    it.key.upper(),
                ),
            )
    try:
        from .runs import record_active_run_unlocks_by_keys

        fresh = [
            (it.key, to_iso(it.unlocked_at) if it.unlocked_at is not None else None)
            for it in enriched
            if it.achieved
        ]
        record_active_run_unlocks_by_keys(
            conn,
            game_id,
            fresh,
            has_per_item_timestamps=False,
            clock=clock,
        )
    except sqlite3.Error:
        pass
    sync_derived_platinums(conn, clock=clock)
    return summary.newly_unlocked, summary.already_unlocked


# -- 1. Stardew Valley --------------------------------------------------------


def discover_stardew_saves(search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        appdata = os.environ.get("APPDATA")
        if appdata:
            sd = Path(appdata) / "StardewValley" / "Saves"
            if sd.is_dir():
                roots.append(sd)
    out: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for sub in root.iterdir():
                if not sub.is_dir():
                    continue
                cand = sub / sub.name
                if cand.is_file():
                    out.append(cand)
        except OSError:
            continue
    return sorted(out)


def parse_stardew_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    unlocked_ids: set[int] = set()
    total_ms = 0
    latest_mtime = datetime(2000, 1, 1, tzinfo=timezone.utc)
    found_any = False
    for p in paths:
        root = _safe_xml_root(p)
        if root is None:
            continue
        found_any = True
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            if mt > latest_mtime:
                latest_mtime = mt
        except OSError:
            pass
        player = root.find("player")
        if player is None:
            continue
        ms_el = player.find("millisecondsPlayed")
        if ms_el is not None and ms_el.text and ms_el.text.strip().isdigit():
            total_ms += int(ms_el.text.strip())
        ach_el = player.find("achievements")
        if ach_el is not None:
            for child in ach_el.findall("int"):
                if child.text and child.text.strip().isdigit():
                    unlocked_ids.add(int(child.text.strip()))
    if not found_any:
        return [], 0.0
    items: list[ImportedAchievement] = []
    for aid in sorted(unlocked_ids):
        key, title = _STARDEW_ACH_MAP.get(aid, (f"stardew_{aid}", f"Stardew Achievement #{aid}"))
        items.append(
            ImportedAchievement(
                key=key,
                title=title,
                description=None,
                achieved=True,
                unlocked_at=latest_mtime,
                platform="local",
            )
        )
    return items, total_ms / 1000.0


# -- 2. Vampire Survivors -----------------------------------------------------


def discover_vampire_survivors_saves(search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        appdata = os.environ.get("APPDATA")
        if appdata:
            for rel in ("Vampire_Survivors/saves", "Vampire_Survivors_Data/saves"):
                cand = Path(appdata) / rel
                if cand.is_dir():
                    roots.append(cand)
    out: list[Path] = []
    for root in roots:
        for fn in ("SaveData.sav", "SaveDataBackup.sav"):
            f = root / fn
            if f.is_file():
                out.append(f)
                break
    return sorted(out)


def parse_vampire_survivors_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    keys: set[str] = set()
    play_secs = 0.0
    latest_mtime = datetime(2000, 1, 1, tzinfo=timezone.utc)
    for p in paths:
        doc = _safe_json_obj(p)
        if doc is None:
            continue
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            if mt > latest_mtime:
                latest_mtime = mt
        except OSError:
            pass
        raw_ach = doc.get("UnlockedAchievements") or doc.get("Achievements")
        if isinstance(raw_ach, list):
            for entry in raw_ach:
                if isinstance(entry, str) and entry.strip():
                    keys.add(entry.strip())
        for pt_key in ("TotalPlayTime", "LifetimeSurvived", "totalPlayTime"):
            val = doc.get(pt_key)
            if isinstance(val, (int, float)) and val > play_secs:
                play_secs = float(val)
    items = [
        ImportedAchievement(
            key=k,
            title=k,
            description=None,
            achieved=True,
            unlocked_at=latest_mtime,
            platform="local",
        )
        for k in sorted(keys)
    ]
    return items, play_secs


# -- 3. Cuphead ---------------------------------------------------------------


def discover_cuphead_saves(search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        appdata = os.environ.get("APPDATA")
        if appdata:
            ch = Path(appdata) / "Cuphead"
            if ch.is_dir():
                roots.append(ch)
    out: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            out.extend(sorted(root.glob("cuphead_player_data_v1_slot_*.sav")))
        except OSError:
            continue
    return out


def parse_cuphead_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    latest_mtime = datetime(2000, 1, 1, tzinfo=timezone.utc)
    best_a_ranks = 0
    best_s_ranks = 0
    best_p_ranks = 0
    best_parries = 0
    best_bosses_beaten = 0
    beat_devil = False
    beat_king_dice = False
    beat_expert = False
    found_any = False

    for p in paths:
        doc = _safe_json_obj(p)
        if doc is None:
            continue
        found_any = True
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            if mt > latest_mtime:
                latest_mtime = mt
        except OSError:
            pass
        ldm = doc.get("levelDataManager")
        levels = ldm.get("levelObjects") if isinstance(ldm, dict) else None
        if isinstance(levels, list):
            a_cnt = s_cnt = p_cnt = beat_cnt = 0
            for lv in levels:
                if not isinstance(lv, dict) or not lv.get("completed"):
                    continue
                beat_cnt += 1
                grade = int(lv.get("grade") or 0)
                diff = int(lv.get("difficultyBeaten") or 0)
                lid = str(lv.get("levelID") or "")
                # Cuphead grades: 9=A-, 10=A, 11=A+, 12=S, 13=P
                if grade >= 9 and grade <= 12:
                    a_cnt += 1
                if grade == 12:
                    s_cnt += 1
                if grade == 13:
                    p_cnt += 1
                if diff >= 2:
                    beat_expert = True
                if "devil" in lid.lower() or lid == "1075122555":
                    beat_devil = True
                if "dice" in lid.lower() or lid == "1075122554":
                    beat_king_dice = True
            best_a_ranks = max(best_a_ranks, a_cnt)
            best_s_ranks = max(best_s_ranks, s_cnt)
            best_p_ranks = max(best_p_ranks, p_cnt)
            best_bosses_beaten = max(best_bosses_beaten, beat_cnt)
        stats = doc.get("statictics") or doc.get("statistics")
        if isinstance(stats, dict):
            p1 = stats.get("playerOne") if isinstance(stats.get("playerOne"), dict) else stats
            parries = int(p1.get("numParriesInRow") or 0)
            best_parries = max(best_parries, parries)

    if not found_any:
        return [], 0.0

    items: list[ImportedAchievement] = []
    def _add(key: str, title: str, done: bool, cur: int | None = None, tgt: int | None = None, unit: str | None = None):
        items.append(
            ImportedAchievement(
                key=key,
                title=title,
                description=None,
                achieved=done,
                unlocked_at=latest_mtime if done else None,
                platform="local",
                progress_current=float(min(cur, tgt)) if (cur is not None and tgt is not None) else None,
                progress_target=float(tgt) if tgt is not None else None,
                progress_unit=unit,
            )
        )

    _add("TakingNames", "Taking Names", best_bosses_beaten >= 1)
    _add("SwingYouSinner", "Swing You Sinner", beat_devil)
    _add("CasinoNight", "Casino Night", beat_king_dice)
    _add("BeatTheDevilAtHisOwnGame", "Beat The Devil At His Own Game", beat_expert)
    _add("PutOnAShow", "Put On a Show", best_s_ranks >= 1, best_s_ranks, 1, "S-rank")
    _add("Pacifist", "Pacifist", best_p_ranks >= 6, best_p_ranks, 6, "P-ranks")
    _add("ParryPerformance", "Parry Performance", best_parries >= 5, best_parries, 5, "parries")
    _add("Sheriff", "Sheriff", best_a_ranks >= 5, best_a_ranks, 5, "A-ranks")
    return items, 0.0


# -- 4. Celeste ---------------------------------------------------------------


def discover_celeste_saves(conn: sqlite3.Connection, search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        gid = _find_game_id(conn, "504230", "Celeste")
        if gid is not None:
            for r in conn.execute(
                "SELECT install_dir FROM game_executables WHERE game_id = ? AND excluded = 0 AND install_dir IS NOT NULL",
                (gid,),
            ):
                sdir = Path(str(r["install_dir"])) / "Saves"
                if sdir.is_dir():
                    roots.append(sdir)
    out: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for f in sorted(root.glob("*.celeste")):
                if f.stem.isdigit():
                    out.append(f)
        except OSError:
            continue
    return out


def parse_celeste_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    latest_mtime = datetime(2000, 1, 1, tzinfo=timezone.utc)
    max_berries = 0
    total_secs = 0.0
    chapters_done: set[int] = set()
    b_sides_done: set[int] = set()
    c_sides_done: set[int] = set()
    found_any = False

    for p in paths:
        root = _safe_xml_root(p)
        if root is None:
            continue
        found_any = True
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            if mt > latest_mtime:
                latest_mtime = mt
        except OSError:
            pass
        tb = root.findtext("TotalStrawberries")
        if tb and tb.strip().isdigit():
            max_berries = max(max_berries, int(tb.strip()))
        tm = root.findtext("Time")
        if tm and tm.strip().isdigit():
            # Celeste stores .NET ticks (10,000,000 ticks = 1 second)
            total_secs += int(tm.strip()) / 10_000_000.0
        for area in root.findall(".//AreaStats"):
            aid_s = area.attrib.get("ID")
            if not aid_s or not aid_s.isdigit():
                continue
            aid = int(aid_s)
            modes = area.findall("./Modes/AreaModeStats")
            if len(modes) >= 1 and modes[0].attrib.get("Completed", "").lower() == "true":
                chapters_done.add(aid)
            if len(modes) >= 2 and modes[1].attrib.get("Completed", "").lower() == "true":
                b_sides_done.add(aid)
            if len(modes) >= 3 and modes[2].attrib.get("Completed", "").lower() == "true":
                c_sides_done.add(aid)

    if not found_any:
        return [], 0.0

    items: list[ImportedAchievement] = []
    for ch_id, title in (
        (1, "Forsaken"),
        (2, "Archaeology"),
        (3, "Checking Out"),
        (4, "Breathe"),
        (5, "In the Mirror"),
        (6, "Reflection"),
        (7, "Celeste"),
        (9, "Heart of the Mountain"),
        (10, "Farewell"),
    ):
        done = ch_id in chapters_done
        items.append(
            ImportedAchievement(
                key=f"celeste_ch{ch_id}",
                title=title,
                description=None,
                achieved=done,
                unlocked_at=latest_mtime if done else None,
                platform="local",
            )
        )
    for tgt, title in ((30, "Strawberry Picker"), (80, "Strawberry Collector"), (175, "Impress Your Friends")):
        done = max_berries >= tgt
        items.append(
            ImportedAchievement(
                key=f"celeste_berries_{tgt}",
                title=title,
                description=None,
                achieved=done,
                unlocked_at=latest_mtime if done else None,
                platform="local",
                progress_current=float(min(max_berries, tgt)),
                progress_target=float(tgt),
                progress_unit="strawberries",
            )
        )
    if len(b_sides_done) >= 8:
        items.append(
            ImportedAchievement(
                key="celeste_all_bsides",
                title="Say Goodbye",
                description=None,
                achieved=True,
                unlocked_at=latest_mtime,
                platform="local",
            )
        )
    if len(c_sides_done) >= 8:
        items.append(
            ImportedAchievement(
                key="celeste_all_csides",
                title="Thanks For Playing",
                description=None,
                achieved=True,
                unlocked_at=latest_mtime,
                platform="local",
            )
        )
    return items, total_secs


# -- 5. Minecraft: Java Edition -----------------------------------------------

_MINECRAFT_ADV_TITLES: dict[str, tuple[str, str]] = {
    "minecraft:story/root": ("Minecraft", "The heart and story of the game"),
    "minecraft:story/mine_stone": ("Stone Age", "Mine Stone with your new Pickaxe"),
    "minecraft:story/upgrade_tools": ("Getting an Upgrade", "Construct a better Pickaxe"),
    "minecraft:story/smelt_iron": ("Acquire Hardware", "Smelt an Iron Ingot"),
    "minecraft:story/obtain_armor": ("Suit Up", "Protect yourself with a piece of iron armor"),
    "minecraft:story/lava_bucket": ("Hot Stuff", "Fill a Bucket with lava"),
    "minecraft:story/iron_tools": ("Isn't It Iron Pick", "Upgrade your Pickaxe"),
    "minecraft:story/deflect_arrow": ("Not Today, Thank You", "Deflect a projectile with a Shield"),
    "minecraft:story/form_obsidian": ("Ice Bucket Challenge", "Obtain a block of Obsidian"),
    "minecraft:story/mine_diamond": ("Diamonds!", "Acquire diamonds"),
    "minecraft:story/enter_the_nether": ("We Need to Go Deeper", "Build, light and enter a Nether Portal"),
    "minecraft:story/shiny_gear": ("Cover Me with Diamonds", "Diamond armor saves lives"),
    "minecraft:story/enchant_item": ("Enchanter", "Enchant an item at an Enchanting Table"),
    "minecraft:story/cure_zombie_villager": ("Zombie Doctor", "Weaken and then cure a Zombie Villager"),
    "minecraft:story/follow_ender_eye": ("Eye Spy", "Follow an Eye of Ender"),
    "minecraft:story/enter_the_end": ("The End?", "Enter the End Portal"),
    "minecraft:nether/return_to_sender": ("Return to Sender", "Destroy a Ghast with a fireball"),
    "minecraft:nether/find_fortress": ("A Terrible Fortress", "Break your way into a Nether Fortress"),
    "minecraft:nether/obtain_blaze_rod": ("Into Fire", "Relieve a Blaze of its rod"),
    "minecraft:nether/brew_potion": ("Local Brewery", "Brew a Potion"),
    "minecraft:nether/summon_wither": ("Withering Heights", "Summon the Wither"),
    "minecraft:nether/create_beacon": ("Bring Home the Beacon", "Construct and place a Beacon"),
    "minecraft:nether/netherite_armor": ("Cover Me in Debris", "Get a full suit of Netherite armor"),
    "minecraft:end/kill_dragon": ("Free the End", "Good luck"),
    "minecraft:end/dragon_egg": ("The Next Generation", "Hold the Dragon Egg"),
    "minecraft:end/elytra": ("Sky's the Limit", "Find Elytra"),
    "minecraft:adventure/kill_a_mob": ("Monster Hunter", "Kill any hostile monster"),
    "minecraft:adventure/trade": ("What a Deal!", "Successfully trade with a Villager"),
    "minecraft:adventure/sleep_in_bed": ("Sweet Dreams", "Sleep in a Bed to change your respawn point"),
    "minecraft:adventure/totem_of_undying": ("Postmortal", "Use a Totem of Undying to cheat death"),
    "minecraft:adventure/hero_of_the_village": ("Hero of the Village", "Successfully defend a village from a raid"),
    "minecraft:husbandry/tame_an_animal": ("Best Friends Forever", "Tame an animal"),
    "minecraft:husbandry/breed_an_animal": ("The Parrots and the Bats", "Breed two animals together"),
}


def discover_minecraft_saves(search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        appdata = os.environ.get("APPDATA")
        if appdata:
            mc = Path(appdata) / ".minecraft" / "saves"
            if mc.is_dir():
                roots.append(mc)
    out: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for world in sorted(root.iterdir()):
                adv_dir = world / "advancements"
                if adv_dir.is_dir():
                    out.extend(sorted(adv_dir.glob("*.json")))
        except OSError:
            continue
    return out


def _minecraft_pretty_adv(key: str) -> tuple[str, str | None]:
    if key in _MINECRAFT_ADV_TITLES:
        return _MINECRAFT_ADV_TITLES[key]
    slug = key.split("/")[-1].replace("_", " ").strip()
    return (slug.title() if slug else key, None)


def parse_minecraft_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    earned: dict[str, datetime] = {}
    play_secs = 0.0
    seen_worlds: set[Path] = set()
    for p in paths:
        doc = _safe_json_obj(p)
        if doc is None:
            continue
        try:
            file_mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        except OSError:
            file_mt = datetime(2020, 1, 1, tzinfo=timezone.utc)
        for adv_key, val in doc.items():
            if not isinstance(adv_key, str) or not isinstance(val, dict):
                continue
            if not adv_key.startswith("minecraft:") or adv_key.startswith("minecraft:recipes/"):
                continue
            if not val.get("done"):
                continue
            ts = file_mt
            crit = val.get("criteria")
            if isinstance(crit, dict):
                for raw_dt in crit.values():
                    if isinstance(raw_dt, str) and len(raw_dt) >= 19:
                        try:
                            parsed = datetime.strptime(raw_dt[:19], "%Y-%m-%d %H:%M:%S").replace(
                                tzinfo=timezone.utc
                            )
                            if parsed < ts:
                                ts = parsed
                        except ValueError:
                            pass
            prev = earned.get(adv_key)
            if prev is None or ts < prev:
                earned[adv_key] = ts
        # Optional sibling stats/*.json playtime (stored in 20Hz game ticks)
        world_dir = p.parent.parent
        if world_dir not in seen_worlds:
            seen_worlds.add(world_dir)
            stats_dir = world_dir / "stats"
            if stats_dir.is_dir():
                for sf in stats_dir.glob("*.json"):
                    sdoc = _safe_json_obj(sf)
                    if not sdoc:
                        continue
                    custom = (sdoc.get("stats") or {}).get("minecraft:custom")
                    if isinstance(custom, dict):
                        ticks = custom.get("minecraft:play_time") or custom.get("minecraft:play_one_minute") or 0
                        if isinstance(ticks, (int, float)) and ticks > 0:
                            play_secs += float(ticks) / 20.0
    items: list[ImportedAchievement] = []
    for k in sorted(earned):
        title, desc = _minecraft_pretty_adv(k)
        items.append(
            ImportedAchievement(
                key=k,
                title=title,
                description=desc,
                achieved=True,
                unlocked_at=earned[k],
                platform="local",
            )
        )
    return items, play_secs


# -- 6. Balatro (raw-DEFLATE Lua table, zero encryption) ----------------------

_BALATRO_STEAM_KEY_RE = re.compile(r'\["([a-z0-9_]+)"\]\s*=\s*true')


def discover_balatro_saves(search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        appdata = os.environ.get("APPDATA")
        if appdata:
            bd = Path(appdata) / "Balatro"
            if bd.is_dir():
                roots.append(bd)
    out: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for p in sorted(root.rglob("profile.jkr")):
                if p.is_file():
                    out.append(p)
        except OSError:
            continue
    return out


def _read_balatro_jkr_text(path: Path) -> str | None:
    try:
        st = path.stat()
        if not path.is_file() or st.st_size == 0 or st.st_size > _MAX_SAVE_FILE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if raw.startswith(b"return "):
        return raw.decode("utf-8", errors="replace")
    try:
        return zlib.decompress(raw, -zlib.MAX_WBITS).decode("utf-8", errors="replace")
    except zlib.error:
        try:
            return zlib.decompress(raw).decode("utf-8", errors="replace")
        except zlib.error:
            return None


def _balatro_extract_int(text: str, field: str) -> int:
    m = re.search(rf'\["{re.escape(field)}"\]\s*=\s*(\d+)', text)
    return int(m.group(1)) if m else 0


def parse_balatro_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    latest_mtime = datetime(2000, 1, 1, tzinfo=timezone.utc)
    max_wins = 0
    max_cards = 0
    max_hands = 0
    max_dollars = 0
    max_hand_score = 0
    max_ante = 0
    found_any = False
    for p in paths:
        txt = _read_balatro_jkr_text(p)
        if not txt:
            continue
        found_any = True
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            if mt > latest_mtime:
                latest_mtime = mt
        except OSError:
            pass
        max_wins = max(max_wins, _balatro_extract_int(txt, "c_wins"))
        max_cards = max(max_cards, _balatro_extract_int(txt, "c_cards_played"))
        max_hands = max(max_hands, _balatro_extract_int(txt, "c_hands_played"))
        max_dollars = max(max_dollars, _balatro_extract_int(txt, "c_dollars_earned"))
        # high_scores["hand"]["amt"]
        hm = re.search(r'\["hand"\]\s*=\s*\{[^}]*\["amt"\]\s*=\s*([0-9.eE+]+)', txt)
        if hm:
            try:
                max_hand_score = max(max_hand_score, int(float(hm.group(1))))
            except ValueError:
                pass
        am = re.search(r'\["furthest_ante"\]\s*=\s*\{[^}]*\["amt"\]\s*=\s*(\d+)', txt)
        if am:
            max_ante = max(max_ante, int(am.group(1)))
    if not found_any:
        return [], 0.0

    items: list[ImportedAchievement] = []
    def _b(key: str, title: str, done: bool, cur: int | None = None, tgt: int | None = None, unit: str | None = None):
        items.append(
            ImportedAchievement(
                key=key,
                title=title,
                description=None,
                achieved=done,
                unlocked_at=latest_mtime if done else None,
                platform="local",
                progress_current=float(min(cur, tgt)) if (cur is not None and tgt is not None) else None,
                progress_target=float(tgt) if tgt is not None else None,
                progress_unit=unit,
            )
        )

    _b("ante_up", "Ante Up!", max_ante >= 4, max_ante, 4, "ante")
    _b("ante_upper", "Ante Upper!", max_ante >= 8, max_ante, 8, "ante")
    _b("heads_up", "Heads Up", max_wins >= 1, max_wins, 1, "wins")
    _b("card_player", "Card Player", max_cards >= 2500, max_cards, 2500, "cards")
    _b("10k", "10K", max_hand_score >= 10_000)
    _b("1000k", "1,000K", max_hand_score >= 1_000_000)
    _b("100000k", "100,000K", max_hand_score >= 100_000_000)
    return items, 0.0


# -- 7. Undertale (plain text INI) --------------------------------------------


def discover_undertale_saves(search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        local = os.environ.get("LOCALAPPDATA")
        if local:
            ud = Path(local) / "UNDERTALE"
            if ud.is_dir():
                roots.append(ud)
    out: list[Path] = []
    for root in roots:
        ini = root / "undertale.ini"
        if ini.is_file():
            out.append(ini)
    return out


def parse_undertale_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    latest_mtime = datetime(2000, 1, 1, tzinfo=timezone.utc)
    found_any = False
    won_neutral = False
    won_pacifist = False
    max_room = 0
    total_secs = 0.0
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            if mt > latest_mtime:
                latest_mtime = mt
        except OSError:
            continue
        found_any = True
        kv: dict[str, float] = {}
        for line in text.splitlines():
            if "=" in line and not line.lstrip().startswith("["):
                k, v = line.split("=", 1)
                v_clean = v.strip().strip('"')
                try:
                    kv[k.strip().lower()] = float(v_clean)
                except ValueError:
                    pass
        if kv.get("won", 0) >= 1 or kv.get("f", 0) >= 1:
            won_neutral = True
        if kv.get("bc", 0) >= 1 or kv.get("end", 0) >= 2:
            won_pacifist = True
        max_room = max(max_room, int(kv.get("room", 0)))
        if kv.get("time", 0) > 0:
            # Undertale stores playtime in 30 FPS frames
            total_secs = max(total_secs, kv["time"] / 30.0)
    if not found_any:
        return [], 0.0
    items: list[ImportedAchievement] = []
    for key, title, done in (
        ("ut_ruins", "Don't Worry Honey", max_room >= 44),
        ("ut_snowdin", "Snowdin Explorer", max_room >= 68),
        ("ut_waterfall", "Waterfall Explorer", max_room >= 134),
        ("ut_hotland", "Hotland Explorer", max_room >= 188),
        ("ut_neutral", "The Barrier", won_neutral),
        ("ut_pacifist", "True Pacifist", won_pacifist),
    ):
        items.append(
            ImportedAchievement(
                key=key,
                title=title,
                description=None,
                achieved=done,
                unlocked_at=latest_mtime if done else None,
                platform="local",
            )
        )
    return items, total_secs


# -- 8. Subnautica (plain JSON gameinfo.json) ---------------------------------


def discover_subnautica_saves(conn: sqlite3.Connection, search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        up = os.environ.get("USERPROFILE")
        if up:
            ll = Path(up) / "AppData" / "LocalLow" / "Unknown Worlds" / "Subnautica" / "Subnautica" / "SavedGames"
            if ll.is_dir():
                roots.append(ll)
        gid = _find_game_id(conn, "264710", "Subnautica")
        if gid is not None:
            for r in conn.execute(
                "SELECT install_dir FROM game_executables WHERE game_id = ? AND excluded = 0 AND install_dir IS NOT NULL",
                (gid,),
            ):
                sdir = Path(str(r["install_dir"])) / "SNAppData" / "SavedGames"
                if sdir.is_dir():
                    roots.append(sdir)
    out: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for slot in sorted(root.iterdir()):
                gi = slot / "gameinfo.json"
                if gi.is_file():
                    out.append(gi)
        except OSError:
            continue
    return out


def parse_subnautica_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    latest_mtime = datetime(2000, 1, 1, tzinfo=timezone.utc)
    total_secs = 0.0
    goals: set[str] = set()
    found_any = False
    for p in paths:
        doc = _safe_json_obj(p)
        if doc is None:
            continue
        found_any = True
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            if mt > latest_mtime:
                latest_mtime = mt
        except OSError:
            pass
        gt = doc.get("gameTime")
        if isinstance(gt, (int, float)) and gt > 0:
            total_secs += float(gt)
        sg = doc.get("storyGoals")
        if isinstance(sg, list):
            for g in sg:
                if isinstance(g, str) and g.strip():
                    goals.add(g.strip().lower())
    if not found_any:
        return [], 0.0

    def _has(*tokens: str) -> bool:
        return any(any(t in g for t in tokens) for g in goals)

    items: list[ImportedAchievement] = []
    for key, title, done in (
        ("sub_feet_wet", "Getting Your Feet Wet", total_secs >= 60.0 or bool(goals)),
        ("sub_habitat", "Seaside Living with an Ocean View", _has("habitat", "base", "builder")),
        ("sub_seamoth", "Personal Propulsion", _has("seamoth")),
        ("sub_cyclops", "40-foot Sub For One", _has("cyclops")),
        ("sub_prawn", "Ordered the Prawn", _has("exosuit", "prawn")),
        ("sub_aurora", "Extinction Event Avoided", _has("auroraradiationfixed", "radiation")),
        ("sub_cure", "Optimal Health", _has("infectedmixin_cured", "player_cured", "cure")),
        ("sub_launch", "Go Among the Stars", _has("rocketlaunch", "neptune")),
    ):
        items.append(
            ImportedAchievement(
                key=key,
                title=title,
                description=None,
                achieved=done,
                unlocked_at=latest_mtime if done else None,
                platform="local",
            )
        )
    return items, total_secs


# -- 8b. Risk of Rain 2 (plain XML UserProfiles/*.xml) ------------------------


def discover_ror2_saves(conn: sqlite3.Connection | None = None, search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        for base_env in ("ProgramFiles(x86)", "ProgramFiles"):
            base = os.environ.get(base_env)
            if base:
                ud = Path(base) / "Steam" / "userdata"
                if ud.is_dir():
                    try:
                        for acct_dir in sorted(ud.iterdir()):
                            up = acct_dir / "632360" / "remote" / "UserProfiles"
                            if up.is_dir():
                                roots.append(up)
                    except OSError:
                        pass
        appdata = os.environ.get("APPDATA")
        if appdata:
            for cand in (
                Path(appdata) / "Risk of Rain 2" / "UserProfiles",
                Path(appdata) / "Hopoo Games, LLC" / "Risk of Rain 2" / "UserProfiles",
            ):
                if cand.is_dir():
                    roots.append(cand)
        if conn is not None:
            gid = _find_game_id(conn, "632360", "Risk of Rain 2")
            if gid is not None:
                for r in conn.execute(
                    "SELECT install_dir FROM game_executables WHERE game_id = ? AND excluded = 0 AND install_dir IS NOT NULL",
                    (gid,),
                ):
                    up = Path(str(r["install_dir"])) / "Risk of Rain 2_Data" / "UserProfiles"
                    if up.is_dir():
                        roots.append(up)
    out: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for xml in sorted(root.glob("*.xml")):
                if xml.is_file():
                    k = str(xml.resolve()).casefold()
                    if k not in seen:
                        seen.add(k)
                        out.append(xml)
        except OSError:
            continue
    return out


def parse_ror2_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    """Parse Risk of Rain 2 XML user profiles (<achievementsList> + <totalTimeAlive>)."""
    earned: dict[str, datetime] = {}
    total_secs = 0.0
    for p in paths:
        root = _safe_xml_root(p)
        if root is None:
            continue
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        except OSError:
            mt = datetime(2020, 1, 1, tzinfo=timezone.utc)
        ach_el = root.find("achievementsList")
        if ach_el is not None and ach_el.text:
            for tok in ach_el.text.split():
                clean = tok.strip()
                if not clean:
                    continue
                prev = earned.get(clean)
                if prev is None or mt < prev:
                    earned[clean] = mt
        # Sum totalTimeAlive across profile stats (in seconds)
        for stat_el in root.findall(".//stat"):
            if str(stat_el.attrib.get("name") or "").strip() == "totalTimeAlive" and stat_el.text:
                try:
                    val = float(stat_el.text.strip())
                    if val > 0:
                        total_secs = max(total_secs, val)
                except ValueError:
                    pass
    items: list[ImportedAchievement] = []
    for tok in sorted(earned):
        # Convert camelCase / snake_case token into readable fallback title (enriched by Steam catalog)
        pretty = re.sub(r"([a-z])([A-Z])", r"\1 \2", tok).replace("_", " ").strip().title()
        items.append(
            ImportedAchievement(
                key=tok,
                title=pretty or tok,
                description=None,
                achieved=True,
                unlocked_at=earned[tok],
                platform="local",
            )
        )
    return items, total_secs


# -- 8c. Slay the Spire (plain JSON preferences/STSAchievements) --------------


def discover_slay_the_spire_saves(
    conn: sqlite3.Connection | None = None,
    search_roots: Sequence[Path] | None = None,
) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        if conn is not None:
            gid = _find_game_id(conn, "646570", "Slay the Spire")
            if gid is not None:
                for r in conn.execute(
                    "SELECT install_dir FROM game_executables WHERE game_id = ? AND excluded = 0 AND install_dir IS NOT NULL",
                    (gid,),
                ):
                    pref = Path(str(r["install_dir"])) / "preferences"
                    if pref.is_dir():
                        roots.append(pref)
        for base_env in ("ProgramFiles(x86)", "ProgramFiles"):
            base = os.environ.get(base_env)
            if base:
                pref = Path(base) / "Steam" / "steamapps" / "common" / "SlayTheSpire" / "preferences"
                if pref.is_dir():
                    roots.append(pref)
    out: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for fname in ("STSAchievements", "STSAchievements.json"):
            cand = root / fname
            if cand.is_file():
                try:
                    k = str(cand.resolve()).casefold()
                except OSError:
                    k = str(cand).casefold()
                if k not in seen:
                    seen.add(k)
                    out.append(cand)
    return out


def parse_slay_the_spire_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    """Parse Slay the Spire preferences/STSAchievements JSON + optional STSData* playtime."""
    earned: dict[str, datetime] = {}
    total_secs = 0.0
    seen_dirs: set[Path] = set()
    for p in paths:
        doc = _safe_json_obj(p)
        if doc is None:
            continue
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        except OSError:
            mt = datetime(2020, 1, 1, tzinfo=timezone.utc)
        for k, v in doc.items():
            if not isinstance(k, str) or not k.strip():
                continue
            truthy = (v is True) or (isinstance(v, str) and v.strip().lower() in ("true", "1", "yes")) or (isinstance(v, (int, float)) and v > 0)
            if not truthy:
                continue
            clean = k.strip()
            prev = earned.get(clean)
            if prev is None or mt < prev:
                earned[clean] = mt
        # Optional sibling character save stats (STSDataTheSilent, STSDataIronclad, etc.)
        pdir = p.parent
        if pdir not in seen_dirs:
            seen_dirs.add(pdir)
            try:
                for sf in pdir.glob("STSData*"):
                    if not sf.is_file():
                        continue
                    sdoc = _safe_json_obj(sf)
                    if not sdoc:
                        continue
                    raw_pt = sdoc.get("PLAYTIME")
                    try:
                        val = float(raw_pt) if raw_pt is not None else 0.0
                        if val > 0:
                            total_secs += val
                    except (TypeError, ValueError):
                        pass
            except OSError:
                pass
    items: list[ImportedAchievement] = []
    for k in sorted(earned):
        pretty = k.replace("_", " ").strip().title()
        items.append(
            ImportedAchievement(
                key=k,
                title=pretty or k,
                description=None,
                achieved=True,
                unlocked_at=earned[k],
                platform="local",
            )
        )
    return items, total_secs


# -- 8d. Brotato (plain JSON %APPDATA%\Brotato\*\save.json) -------------------


def discover_brotato_saves(search_roots: Sequence[Path] | None = None) -> list[Path]:
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        appdata = os.environ.get("APPDATA")
        if appdata:
            bd = Path(appdata) / "Brotato"
            if bd.is_dir():
                roots.append(bd)
    out: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for sf in sorted(root.rglob("save*.json")):
                if sf.is_file():
                    k = str(sf.resolve()).casefold()
                    if k not in seen:
                        seen.add(k)
                        out.append(sf)
        except OSError:
            continue
    return out


def parse_brotato_saves(paths: Sequence[Path]) -> tuple[list[ImportedAchievement], float]:
    """Parse Brotato save.json (`challenges_completed` list)."""
    earned: dict[str, datetime] = {}
    for p in paths:
        doc = _safe_json_obj(p)
        if doc is None:
            continue
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        except OSError:
            mt = datetime(2020, 1, 1, tzinfo=timezone.utc)
        completed = doc.get("challenges_completed")
        if isinstance(completed, list):
            for entry in completed:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                clean = entry.strip()
                prev = earned.get(clean)
                if prev is None or mt < prev:
                    earned[clean] = mt
    items: list[ImportedAchievement] = []
    for chal in sorted(earned):
        # Brotato saves keys like "chal_well_rounded" -> Steam key/title matched by _enrich_and_record
        slug = chal[5:] if chal.lower().startswith("chal_") else chal
        pretty = slug.replace("_", " ").strip().title()
        items.append(
            ImportedAchievement(
                key=chal,
                title=pretty or chal,
                description=None,
                achieved=True,
                unlocked_at=earned[chal],
                platform="local",
            )
        )
    return items, 0.0


# -- 9. Generic Unencrypted Save-Flag Scanner (any PC game) -------------------

_GENERIC_SAVE_MAX_BYTES = 512 * 1024
_GENERIC_SAVE_NORM_RE = re.compile(r"[^a-z0-9]+")
_GENERIC_SAVE_B64_JSON_RE = re.compile(r"(ey(?:J|A)[A-Za-z0-9+/=_-]{16,})")
_GENERIC_SAVE_KEY_TAIL_NUM_RE = re.compile(r"_(\d{1,3})$")
_GENERIC_SAVE_SKIP_EXTS: frozenset[str] = frozenset(
    {
        ".exe",
        ".dll",
        ".pdb",
        ".pak",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".bmp",
        ".ico",
        ".mp3",
        ".wav",
        ".ogg",
        ".flac",
        ".mp4",
        ".webm",
        ".avi",
        ".mkv",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".zip",
        ".7z",
        ".rar",
        ".log",
        ".dmp",
        ".bak",
        ".tmp",
    }
)
_GENERIC_SAVE_SKIP_FOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "game",
        "games",
        "client",
        "main",
        "app",
        "apps",
        "bin",
        "binaries",
        "win64",
        "win32",
        "windows",
        "windowsnoeditor",
        "x64",
        "x86",
        "start",
        "play",
        "launcher",
        "data",
        "temp",
        "tmp",
        "cache",
        "logs",
        "microsoft",
        "google",
        "steam",
        "epic",
        "unity",
        "unreal",
        "godot",
        "common",
        "retail",
        "release",
        "build",
        "shipping",
        "sandbox",
        "demo",
        "save",
        "saves",
        "savedata",
        "settings",
        "config",
        "local",
        "remote",
    }
)
_NON_ACH_SAVE_KEYS: frozenset[str] = frozenset(
    {
        "language",
        "lang",
        "locale",
        "volume",
        "music",
        "sound",
        "sfx",
        "audio",
        "fullscreen",
        "windowed",
        "resolution",
        "width",
        "height",
        "vsync",
        "fps",
        "version",
        "build",
        "playtime",
        "time",
        "timestamp",
        "level",
        "health",
        "hp",
        "mp",
        "mana",
        "stamina",
        "score",
        "points",
        "coins",
        "gold",
        "money",
        "cash",
        "settings",
        "options",
        "controls",
        "tutorial",
        "chapter",
        "stage",
        "scene",
        "room",
        "difficulty",
        "slot",
        "name",
        "playername",
        "username",
        "seed",
        "muted",
        "subtitles",
        "brightness",
        "gamma",
        "sensitivity",
        "newgamestarted",
    }
)
_ACH_CONTAINER_KEYS: frozenset[str] = frozenset(
    {
        "achievements",
        "unlockedachievements",
        "earnedachievements",
        "completedachievements",
        "trophies",
        "unlockedtrophies",
        "earned",
        "unlocked",
    }
)
# Optional per-Steam-AppID declarative key aliases when a game's save uses shorthand/typos
# or one counter feeds multiple tiered achievements (strictly unencrypted saves).
_GENERIC_SAVE_KEY_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    # Print I Love U (Steam 4796160): %LOCALAPPDATA%\pilu\pilu.txt (Base64 JSON)
    "4796160": {
        "gamefakecompletd": ("FAKE_ENDING",),
        "gamefakecompleted": ("FAKE_ENDING",),
        "gamecompleted": ("REAL_ENDING",),
        "secretcode": ("SECRET_CODE",),
        "honesty": ("HONESTY",),
        "toomuchhonesty": ("HONESTY", "NOT_ALICE_3"),
        "trashbin": ("TRASH_BIN",),
    },
}


def _norm_save_token(raw: str) -> str:
    return _GENERIC_SAVE_NORM_RE.sub("", raw.strip().casefold())


def _extract_unencrypted_structured_doc(path: Path) -> Any | None:
    """Parse plain JSON, Base64-wrapped JSON (incl. hex-hash-prefixed GameMaker saves), INI, or XML."""
    try:
        if not path.is_file() or path.stat().st_size > _GENERIC_SAVE_MAX_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw or b"\x00\x00\x00\x00" in raw[:64]:
        return None
    try:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16").strip()
        else:
            text = raw.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return None

    # 1. Plain JSON
    if text[0] in "{[":
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

    # 2. Base64-encoded plain JSON (e.g. GameMaker <hash><base64_json> or standalone base64 JSON)
    if len(text) >= 20 and "\n" not in text[:200]:
        m = _GENERIC_SAVE_B64_JSON_RE.search(text)
        if m:
            b64_part = m.group(1)
            pad = (-len(b64_part)) % 4
            try:
                decoded = base64.b64decode(b64_part + ("=" * pad), validate=False)
                # Strip trailing NUL padding sometimes appended by GameMaker buffers
                decoded_str = decoded.rstrip(b"\x00").decode("utf-8", errors="strict").strip()
                if decoded_str.startswith(("{", "[")):
                    return json.loads(decoded_str)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                pass

    # 3. Plain XML (with strict XXE guard)
    if text.startswith("<") and not _XXE_GUARD_RE.search(raw[:4096]):
        try:
            root = ET.fromstring(text)
            flat: dict[str, Any] = {}
            for elem in root.iter():
                tag = elem.tag.split("}", 1)[-1]
                val = (elem.text or "").strip()
                if tag and val and len(val) <= 128:
                    flat[tag] = val
                for ak, av in elem.attrib.items():
                    if ak and av and len(av) <= 128:
                        flat[f"{tag}_{ak}"] = av
            if flat:
                return flat
        except ET.ParseError:
            pass

    # 4. Plain INI / key=value text
    if "=" in text and ("\n" in text or text.startswith("[")):
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.optionxform = lambda o: o  # type: ignore[method-assign]
        try:
            ini_src = text if text.lstrip().startswith("[") else "[root]\n" + text
            parser.read_string(ini_src)
            out: dict[str, Any] = {}
            for sec in parser.sections():
                sec_dict = dict(parser.items(sec))
                if sec == "root":
                    out.update(sec_dict)
                else:
                    out[sec] = sec_dict
            if out:
                return out
        except configparser.Error:
            pass

    return None


def _candidate_save_tokens_for_game(conn: sqlite3.Connection, game_id: int) -> set[str]:
    """Collect safe normalized folder-name tokens from a game's title, aliases, exe stem, and Unity *_Data."""
    from .discovery import find_exes

    tokens: set[str] = set()

    def _add(raw: str | None) -> None:
        if not raw:
            return
        nt = _norm_save_token(raw)
        if len(nt) >= 3 and nt not in _GENERIC_SAVE_SKIP_FOLDER_TOKENS:
            tokens.add(nt)

    grow = conn.execute("SELECT name FROM games WHERE id = ?", (game_id,)).fetchone()
    if grow:
        _add(str(grow["name"]))
    for arow in conn.execute("SELECT alias FROM game_aliases WHERE game_id = ?", (game_id,)):
        _add(str(arow["alias"]))
    for ex in conn.execute(
        "SELECT process_name, exe_path, install_dir FROM game_executables WHERE game_id = ? AND excluded = 0",
        (game_id,),
    ):
        if ex["process_name"]:
            _add(Path(str(ex["process_name"])).stem)
        if ex["exe_path"]:
            ep = Path(str(ex["exe_path"]))
            _add(ep.stem)
        raw_dir = str(ex["install_dir"] or "").strip()
        if raw_dir and not raw_dir.startswith("{DRIVE}:"):
            idir = Path(raw_dir)
            if idir.is_dir():
                try:
                    exes, _ = find_exes(idir, max_depth=2)
                    for e in exes[:3]:
                        _add(e.stem)
                    for child in sorted(idir.iterdir(), key=lambda p: p.name.lower())[:16]:
                        if child.is_dir() and child.name.lower().endswith("_data") and len(child.name) > 5:
                            _add(child.name[:-5])
                except OSError:
                    pass
    return tokens


def _default_generic_save_roots() -> list[tuple[Path, int]]:
    """Return ``(root_dir, match_depth)`` pairs for standard OS per-game save locations."""
    roots: list[tuple[Path, int]] = []
    for env_key in ("LOCALAPPDATA", "APPDATA"):
        val = os.environ.get(env_key)
        if val and Path(val).is_dir():
            roots.append((Path(val), 1))
    home = Path.home()
    ll = home / "AppData" / "LocalLow"
    if ll.is_dir():
        roots.append((ll, 2))
    my_games = home / "Documents" / "My Games"
    if my_games.is_dir():
        roots.append((my_games, 1))
    saved_games = home / "Saved Games"
    if saved_games.is_dir():
        roots.append((saved_games, 1))
    return roots


def discover_generic_save_files_for_game(
    conn: sqlite3.Connection,
    game_id: int,
    *,
    search_roots: Sequence[tuple[Path, int]] | None = None,
) -> list[Path]:
    """Find small unencrypted save files belonging to ``game_id`` across standard OS save roots."""
    tokens = _candidate_save_tokens_for_game(conn, game_id)
    if not tokens:
        return []

    matched_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    def _add_dir(p: Path) -> None:
        try:
            if not p.is_dir():
                return
            k = str(p.resolve()).casefold()
        except OSError:
            return
        if k not in seen_dirs:
            seen_dirs.add(k)
            matched_dirs.append(p.resolve())

    roots = list(search_roots) if search_roots is not None else _default_generic_save_roots()
    for root, depth in roots:
        try:
            if not root.is_dir():
                continue
            children = list(root.iterdir())
        except OSError:
            continue
        for ch in children:
            try:
                if not ch.is_dir() or ch.is_symlink() or ch.name.startswith("."):
                    continue
            except OSError:
                continue
            if _norm_save_token(ch.name) in tokens:
                _add_dir(ch)
                continue
            if depth >= 2:
                try:
                    for gc in ch.iterdir():
                        if gc.is_dir() and not gc.is_symlink() and _norm_save_token(gc.name) in tokens:
                            _add_dir(gc)
                except OSError:
                    continue

    # Also check game install_dir/save(s) subfolders
    for ex in conn.execute(
        "SELECT install_dir FROM game_executables WHERE game_id = ? AND excluded = 0 AND install_dir IS NOT NULL",
        (game_id,),
    ):
        raw_dir = str(ex["install_dir"] or "").strip()
        if not raw_dir or raw_dir.startswith("{DRIVE}:"):
            continue
        base = Path(raw_dir)
        for sub in ("saves", "save", "savedata", "SaveData"):
            _add_dir(base / sub)

    files: list[Path] = []
    seen_files: set[str] = set()
    for sdir in matched_dirs:
        stack: list[tuple[Path, int]] = [(sdir, 0)]
        while stack and len(files) < 16:
            cur, d = stack.pop()
            try:
                entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for ent in entries:
                try:
                    if ent.is_symlink():
                        continue
                    if ent.is_file():
                        if ent.suffix.lower() in _GENERIC_SAVE_SKIP_EXTS:
                            continue
                        st = ent.stat()
                        if st.st_size == 0 or st.st_size > _GENERIC_SAVE_MAX_BYTES:
                            continue
                        rk = str(ent.resolve()).casefold()
                        if rk not in seen_files:
                            seen_files.add(rk)
                            files.append(ent.resolve())
                    elif ent.is_dir() and d < 2 and not ent.name.startswith("."):
                        stack.append((ent, d + 1))
                except OSError:
                    continue
    return files


def _to_numeric_or_bool(val: Any) -> tuple[bool, float | None]:
    """Return ``(is_truthy, numeric_value_if_any)`` for a save-file scalar."""
    if isinstance(val, bool):
        return val, (1.0 if val else 0.0)
    if isinstance(val, (int, float)):
        return (val >= 1.0), float(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "yes", "on", "unlocked", "earned", "completed"):
            return True, 1.0
        if s in ("false", "no", "off", "locked", ""):
            return False, 0.0
        try:
            num = float(s)
            return (num >= 1.0), num
        except ValueError:
            return False, None
    return False, None


def parse_generic_unencrypted_save_files(
    conn: sqlite3.Connection,
    game_id: int,
    paths: Sequence[Path],
) -> list[ImportedAchievement]:
    """Match unencrypted JSON / Base64-JSON / INI / XML save flags strictly against ``game_id``'s catalog."""
    if not paths:
        return []
    catalog_rows = conn.execute(
        """
        SELECT key, title, description
        FROM achievements
        WHERE game_id = ? AND source = 'platform_import'
        ORDER BY id
        """,
        (game_id,),
    ).fetchall()
    if not catalog_rows:
        return []

    steam_links = {
        str(r[0]).strip()
        for r in conn.execute(
            "SELECT external_id FROM game_external_ids WHERE game_id = ? AND lower(platform) = 'steam'",
            (game_id,),
        )
    }
    alias_map: dict[str, tuple[str, ...]] = {}
    for aid in steam_links:
        alias_map.update(_GENERIC_SAVE_KEY_ALIASES.get(aid, {}))

    by_exact_key: dict[str, sqlite3.Row] = {}
    by_safe_key: dict[str, sqlite3.Row] = {}
    by_safe_title: dict[str, sqlite3.Row] = {}
    by_container_token: dict[str, sqlite3.Row] = {}

    for row in catalog_rows:
        raw_k = str(row["key"] or "").strip()
        raw_t = str(row["title"] or "").strip()
        if not raw_k:
            continue
        by_exact_key[raw_k.casefold()] = row
        nk = _norm_save_token(raw_k)
        nt = _norm_save_token(raw_t)
        if nk:
            by_container_token.setdefault(nk, row)
        if nt:
            by_container_token.setdefault(nt, row)
        if (
            nk
            and not nk.isdigit()
            and nk not in _NON_ACH_SAVE_KEYS
            and (len(nk) >= 5 or ("_" in raw_k and len(nk) >= 4))
        ):
            by_safe_key.setdefault(nk, row)
        if (
            nt
            and not nt.isdigit()
            and nt not in _NON_ACH_SAVE_KEYS
            and ((len(nt) >= 6 and " " in raw_t) or len(nt) >= 8)
        ):
            by_safe_title.setdefault(nt, row)

    # Track best observed state per catalog achievement key
    matched: dict[str, tuple[sqlite3.Row, bool, float | None, float | None, datetime]] = {}

    def _record_hit(row: sqlite3.Row, achieved: bool, cur: float | None, tgt: float | None, mt: datetime) -> None:
        k = str(row["key"])
        prev = matched.get(k)
        if prev is None:
            matched[k] = (row, achieved, cur, tgt, mt)
            return
        _pr, p_ach, p_cur, p_tgt, p_mt = prev
        best_ach = p_ach or achieved
        best_cur = max(x for x in (p_cur, cur) if x is not None) if (p_cur is not None or cur is not None) else None
        best_tgt = tgt if tgt is not None else p_tgt
        best_mt = mt if mt > p_mt else p_mt
        matched[k] = (row, best_ach, best_cur, best_tgt, best_mt)

    def _eval_match(row: sqlite3.Row, val: Any, mt: datetime) -> None:
        truthy, num = _to_numeric_or_bool(val)
        raw_k = str(row["key"])
        m_num = _GENERIC_SAVE_KEY_TAIL_NUM_RE.search(raw_k)
        if m_num and num is not None:
            tgt = float(int(m_num.group(1)))
            if 2.0 <= tgt <= 100.0:
                _record_hit(row, num >= tgt, min(max(0.0, num), tgt), tgt, mt)
                return
        if truthy:
            _record_hit(row, True, None, None, mt)

    def _walk_doc(node: Any, mt: datetime, *, in_ach_container: bool = False, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, dict):
            for raw_k, v in node.items():
                k_str = str(raw_k).strip()
                nk = _norm_save_token(k_str)
                if not nk:
                    continue
                is_container = in_ach_container or (nk in _ACH_CONTAINER_KEYS)
                # Try direct alias (may feed multiple tiered achievements) / key / title match
                refs: list[sqlite3.Row] = []
                if nk in alias_map:
                    for target_k in alias_map[nk]:
                        r_hit = by_exact_key.get(target_k.casefold())
                        if r_hit is not None:
                            refs.append(r_hit)
                if not refs:
                    single = by_safe_key.get(nk) or by_safe_title.get(nk)
                    if single is None and in_ach_container:
                        single = by_container_token.get(nk)
                    if single is not None:
                        refs.append(single)

                if refs:
                    for ref in refs:
                        if isinstance(v, dict):
                            for flag_k in ("earned", "achieved", "unlocked", "completed", "haveachieved", "state"):
                                if flag_k in {str(x).lower() for x in v}:
                                    fv = next(val_i for key_i, val_i in v.items() if str(key_i).lower() == flag_k)
                                    _eval_match(ref, fv, mt)
                                    break
                        elif not isinstance(v, list):
                            _eval_match(ref, v, mt)
                elif isinstance(v, (dict, list)):
                    _walk_doc(v, mt, in_ach_container=is_container, depth=depth + 1)
        elif isinstance(node, list) and in_ach_container:
            for elem in node:
                if isinstance(elem, str):
                    ne = _norm_save_token(elem)
                    ref = by_container_token.get(ne)
                    if ref is not None:
                        _record_hit(ref, True, None, None, mt)
                elif isinstance(elem, dict):
                    _walk_doc(elem, mt, in_ach_container=True, depth=depth + 1)

    for p in paths:
        doc = _extract_unencrypted_structured_doc(p)
        if doc is None:
            continue
        try:
            mt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        except OSError:
            mt = utc_now()
        _walk_doc(doc, mt)
        # Print I Love U (4796160): Trash Bin notes progress (Note_1, Note_2_Bad, Note_2_Good, Note_3_Bad, Note_3_Good)
        if "4796160" in steam_links and isinstance(doc, dict) and "trash_bin" in by_exact_key:
            note_keys = ("note1", "note2bad", "note2good", "note3bad", "note3good")
            norm_doc = {_norm_save_token(str(k)): v for k, v in doc.items()}
            if any(nk in norm_doc for nk in note_keys):
                read_count = sum(1 for nk in note_keys if _to_numeric_or_bool(norm_doc.get(nk))[0])
                _record_hit(by_exact_key["trash_bin"], read_count >= len(note_keys), float(read_count), float(len(note_keys)), mt)

    out: list[ImportedAchievement] = []
    for row, ach, cur, tgt, mt in matched.values():
        out.append(
            ImportedAchievement(
                key=str(row["key"]),
                title=str(row["title"] or row["key"]),
                description=row["description"],
                achieved=ach,
                unlocked_at=mt if ach else None,
                platform="local",
                progress_current=cur,
                progress_target=tgt,
            )
        )
    return out


def sync_generic_unencrypted_game_saves(
    conn: sqlite3.Connection,
    *,
    game_id: int | None = None,
    search_roots: Sequence[tuple[Path, int]] | None = None,
    clock: Clock = utc_now,
) -> list[GameSaveSyncResult]:
    """Scan unencrypted save files for any PC game with locked achievements and sync matching flags."""
    if game_id is not None:
        target_ids = [int(game_id)]
    else:
        # Target PC games that have at least one platform_import achievement definition and an executable/install_dir
        target_ids = [
            int(r[0])
            for r in conn.execute(
                """
                SELECT DISTINCT g.id
                FROM games g
                JOIN game_executables ge ON ge.game_id = g.id AND ge.excluded = 0
                JOIN achievements a ON a.game_id = g.id AND a.source = 'platform_import'
                WHERE g.category = 'game' AND g.hidden = 0
                ORDER BY g.id
                """
            ).fetchall()
        ]
    results: list[GameSaveSyncResult] = []
    for gid in target_ids:
        paths = discover_generic_save_files_for_game(conn, gid, search_roots=search_roots)
        if not paths:
            continue
        items = parse_generic_unencrypted_save_files(conn, gid, paths)
        if not items:
            continue
        newly, already = _enrich_and_record(
            conn,
            game_id=gid,
            adapter_id="generic_save",
            items=items,
            playtime_seconds=0.0,
            clock=clock,
        )
        if newly > 0 or already > 0 or any(it.progress_target is not None for it in items):
            results.append(
                GameSaveSyncResult(
                    game_key="generic_save",
                    game_id=gid,
                    files_scanned=len(paths),
                    newly_unlocked=newly,
                    already_unlocked=already,
                    playtime_seconds=0.0,
                )
            )
    return results


# -- Unified Coordinator ------------------------------------------------------


def _find_game_id(conn: sqlite3.Connection, steam_appid: str, title: str) -> int | None:
    if steam_appid:
        by_ext = find_game_by_external_id(conn, "steam", steam_appid)
        if by_ext is not None:
            return by_ext.id
    by_name = find_game_loose(conn, title)
    return by_name.id if by_name is not None else None


def sync_known_game_saves(
    conn: sqlite3.Connection,
    *,
    game_id: int | None = None,
    clock: Clock = utc_now,
) -> list[GameSaveSyncResult]:
    """Sync built-in unencrypted PC save trackers (Stardew, VS, Cuphead, Celeste, Minecraft, Balatro, Undertale, Subnautica)."""
    results: list[GameSaveSyncResult] = []
    specs = (
        ("stardew_valley", "413150", "Stardew Valley", lambda: discover_stardew_saves(), parse_stardew_saves),
        ("vampire_survivors", "1794680", "Vampire Survivors", lambda: discover_vampire_survivors_saves(), parse_vampire_survivors_saves),
        ("cuphead", "268910", "Cuphead", lambda: discover_cuphead_saves(), parse_cuphead_saves),
        ("celeste", "504230", "Celeste", lambda: discover_celeste_saves(conn), parse_celeste_saves),
        ("minecraft", "", "Minecraft", lambda: discover_minecraft_saves(), parse_minecraft_saves),
        ("balatro", "2379780", "Balatro", lambda: discover_balatro_saves(), parse_balatro_saves),
        ("undertale", "391540", "Undertale", lambda: discover_undertale_saves(), parse_undertale_saves),
        ("subnautica", "264710", "Subnautica", lambda: discover_subnautica_saves(conn), parse_subnautica_saves),
        ("ror2", "632360", "Risk of Rain 2", lambda: discover_ror2_saves(conn), parse_ror2_saves),
        ("slay_the_spire", "646570", "Slay the Spire", lambda: discover_slay_the_spire_saves(conn), parse_slay_the_spire_saves),
        ("brotato", "1942280", "Brotato", lambda: discover_brotato_saves(), parse_brotato_saves),
    )
    for gkey, appid, title, discover_fn, parse_fn in specs:
        gid = _find_game_id(conn, appid, title)
        if gid is None or (game_id is not None and gid != game_id):
            continue
        paths = discover_fn()
        if not paths:
            continue
        items, pt_secs = parse_fn(paths)
        newly, already = _enrich_and_record(
            conn,
            game_id=gid,
            adapter_id=f"{gkey}_save",
            items=items,
            playtime_seconds=pt_secs,
            clock=clock,
        )
        results.append(
            GameSaveSyncResult(
                game_key=gkey,
                game_id=gid,
                files_scanned=len(paths),
                newly_unlocked=newly,
                already_unlocked=already,
                playtime_seconds=pt_secs,
            )
        )
    # Also run the general-purpose unencrypted save-flag scanner (handles GameMaker Base64 JSON,
    # Unity/Godot/indie JSON, INI, and XML saves whose flags match the game's achievement catalog).
    handled_gids = {r.game_id for r in results}
    if game_id is not None:
        if game_id not in handled_gids:
            results.extend(sync_generic_unencrypted_game_saves(conn, game_id=game_id, clock=clock))
    else:
        for gr in sync_generic_unencrypted_game_saves(conn, clock=clock):
            if gr.game_id not in handled_gids:
                results.append(gr)
    return results
