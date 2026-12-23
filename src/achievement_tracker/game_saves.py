"""Pure-Python read-only save-file achievement readers for popular offline/standalone PC games.

Supported games (all 100% unencrypted plain XML/JSON — zero DRM bypass, zero
proprietary decryption keys, zero process handles):
* **Stardew Valley** (Steam ``413150``): ``%APPDATA%\\StardewValley\\Saves\\<Farm>\\<Farm>`` (XML)
* **Vampire Survivors** (Steam ``1794680``): ``%APPDATA%\\Vampire_Survivors\\saves\\SaveData.sav`` (JSON)
* **Cuphead** (Steam ``268910``): ``%APPDATA%\\Cuphead\\cuphead_player_data_v1_slot_*.sav`` (JSON)
* **Celeste** (Steam ``504230``): ``<install_dir>\\Saves\\*.celeste`` (XML)

Every unlock is recorded with honest ``source='game_connector'``,
``origin='connector'``, ``verification_level='connector_reported'`` provenance,
enriched with any existing Steam/PSN catalog metadata, mirrored into active
Replay Runs, and feeds monotonic save playtime.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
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
        if fresh:
            record_active_run_unlocks_by_keys(conn, game_id, fresh, clock=clock)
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


# -- Unified Coordinator ------------------------------------------------------


def _find_game_id(conn: sqlite3.Connection, steam_appid: str, title: str) -> int | None:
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
    """Sync Stardew Valley, Vampire Survivors, Cuphead, and Celeste local saves if installed."""
    results: list[GameSaveSyncResult] = []
    specs = (
        ("stardew_valley", "413150", "Stardew Valley", lambda: discover_stardew_saves(), parse_stardew_saves),
        ("vampire_survivors", "1794680", "Vampire Survivors", lambda: discover_vampire_survivors_saves(), parse_vampire_survivors_saves),
        ("cuphead", "268910", "Cuphead", lambda: discover_cuphead_saves(), parse_cuphead_saves),
        ("celeste", "504230", "Celeste", lambda: discover_celeste_saves(conn), parse_celeste_saves),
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
    return results
