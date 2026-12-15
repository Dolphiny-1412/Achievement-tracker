from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path

from achievement_tracker.db import open_database
from achievement_tracker.dedup import deduplicate_catalog_rows, normalize_achievement_title
from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.registry import add_game
from achievement_tracker.scoring import load_profile_score
from achievement_tracker.server import (
    build_achievements,
    build_summary,
    build_v1_events,
    make_server,
)
from achievement_tracker.unlocks import record_imported_achievements, record_manual_achievement


def test_normalize_title_handles_smart_quotes_and_trademarks() -> None:
    assert normalize_achievement_title("Elden Lord’s Grace™") == normalize_achievement_title(
        "Elden Lord's Grace"
    )
    assert normalize_achievement_title("Master of Rings.") == normalize_achievement_title(
        "Master of Rings"
    )


def test_cross_platform_psn_and_steam_deduplicated_across_summary_catalog_and_score(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "ELDEN RING")
        # PSN has 3 trophies (2 unlocked, with grades)
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement(
                    key="psn_0",
                    title="Elden Ring",
                    description="Obtained all trophies.",
                    achieved=False,
                    platform="psn",
                    grade="platinum",
                ),
                ImportedAchievement(
                    key="psn_1",
                    title="Elden Lord’s Rise",
                    description="Achieved the Elden Lord ending.",
                    achieved=True,
                    unlocked_at=datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc),
                    platform="psn",
                    grade="gold",
                ),
                ImportedAchievement(
                    key="psn_2",
                    title="Margit, the Fell Omen",
                    description="Defeated Margit.",
                    achieved=False,
                    platform="psn",
                    grade="bronze",
                ),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        # Steam has the SAME 3 achievements (ungraded; Margit unlocked on Steam, Elden Lord locked on Steam)
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement(
                    key="steam_0",
                    title="Elden Ring",
                    description="Obtained all achievements.",
                    achieved=False,
                    platform="steam",
                ),
                ImportedAchievement(
                    key="steam_1",
                    title="Elden Lord's Rise",
                    description="Achieved the Elden Lord ending.",
                    achieved=False,
                    platform="steam",
                ),
                ImportedAchievement(
                    key="steam_2",
                    title="Margit, the Fell Omen",
                    description="Defeated Margit.",
                    achieved=True,
                    unlocked_at=datetime(2026, 1, 10, 18, 0, tzinfo=timezone.utc),
                    platform="steam",
                ),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        # Plus 1 manual achievement with same title -> must NEVER merge with platform_import!
        record_manual_achievement(conn, game_id=gid, key="man_margit", title="Margit, the Fell Omen")

        # Unified summary: 3 deduplicated official + 1 manual = 4 total, 3 unlocked (not 7 total!)
        summary = build_summary(conn)
        game = summary["games"][0]
        assert game["achievement_total"] == 4
        assert game["unlock_count"] == 3
        assert summary["total_definitions"] == 4
        assert summary["total_unlocks"] == 3
        # Grades preserved: Elden Lord (gold from PSN) + Margit (bronze from PSN, unlocked on Steam!)
        assert summary["trophy_grades"]["gold"] == 1
        assert summary["trophy_grades"]["bronze"] == 1

        # Unified score counts Gold (90) + Bronze (15) = 105 (manual/self_reported earns 0 XP; never double-counted!)
        score = load_profile_score(conn)
        assert score.total_points == 90 + 15

        # Unified /api/achievements shows 4 items (3 unified official + 1 manual)
        unified = build_achievements(conn, game_id=gid)
        assert unified["catalog_total"] == 4
        by_title_src = {(a["title"], a["source"]): a for a in unified["catalog"]}
        margit_official = by_title_src[("Margit, the Fell Omen", "platform_import")]
        assert margit_official["unlocked"] is True
        assert margit_official["platform"] == "psn"
        assert margit_official["grade"] == "bronze"
        assert margit_official["platforms"] == ["psn", "steam"]
        assert margit_official["unlocked_platforms"] == ["steam"]
        assert ("Margit, the Fell Omen", "tracker_manual") in by_title_src

        # Live event feed also borrows PSN trophy grade when Steam unlocks Margit!
        evts_er = build_v1_events(conn)["events"]
        margit_evt = next(e for e in evts_er if e["title"] == "Margit, the Fell Omen" and e["platform"] == "steam")
        assert margit_evt["grade"] == "bronze"
        assert margit_evt["platforms"] == ["psn", "steam"]

        # Filtering to one specific platform still returns exact raw platform rows (lossless!),
        # while retaining cross-platform tags so you know where else the achievement exists.
        steam_only = build_achievements(conn, game_id=gid, platform="steam")
        assert steam_only["catalog_total"] == 3
        assert sum(1 for a in steam_only["catalog"] if a["unlocked"]) == 1
        assert all(a["platforms"] == ["psn", "steam"] for a in steam_only["catalog"])

        psn_only = build_achievements(conn, game_id=gid, platform="psn")
        assert psn_only["catalog_total"] == 3
        assert sum(1 for a in psn_only["catalog"] if a["unlocked"]) == 1
        assert all(a["platforms"] == ["psn", "steam"] for a in psn_only["catalog"])
    finally:
        conn.close()


def test_same_platform_duplicate_titles_are_never_collapsed() -> None:
    rows = [
        {"achievement_id": 1, "game_id": 1, "source": "platform_import", "platform": "psn", "title": "Chapter Complete", "unlocked": True, "unlocked_at": "2026-01-01T00:00:00.000Z"},
        {"achievement_id": 2, "game_id": 1, "source": "platform_import", "platform": "psn", "title": "Chapter Complete", "unlocked": False, "unlocked_at": None},
    ]
    out = deduplicate_catalog_rows(rows)
    assert len(out) == 2


def test_rarity_sorting_and_steam_global_rarity_sync(tmp_path: Path) -> None:
    from achievement_tracker.adapters import HttpResponse
    from achievement_tracker.adapters.steam import (
        fetch_steam_global_rarity,
        sync_steam_rarity_for_database,
    )
    from achievement_tracker.plugins import set_plugin_enabled
    from achievement_tracker.registry import set_external_id

    data_dir = tmp_path / "data"
    set_plugin_enabled(data_dir, "steam", True)

    class _MockHttp:
        def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
            return HttpResponse(
                status=200,
                body=json.dumps(
                    {
                        "achievementpercentages": {
                            "achievements": [
                                {"name": "ACH_COMMON", "percent": 74.5},
                                {"name": "ACH_ULTRA", "percent": 0.8},
                                {"name": "ACH_RARE", "percent": 11.2},
                            ]
                        }
                    }
                ).encode("utf-8"),
            )

    pcts = fetch_steam_global_rarity("1245620", data_dir=data_dir, fetcher=_MockHttp())
    assert pcts == {"ACH_COMMON": 74.5, "ACH_ULTRA": 0.8, "ACH_RARE": 11.2}

    conn = open_database(data_dir / "tracker.db")
    try:
        gid = add_game(conn, "ELDEN RING")
        set_external_id(conn, gid, "steam", "1245620")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("ACH_COMMON", "First Step", None, True, platform="steam"),
                ImportedAchievement("ACH_RARE", "Shardbearer", None, False, platform="steam"),
                ImportedAchievement("ACH_ULTRA", "True Mastery", None, False, platform="steam"),
                ImportedAchievement("ACH_UNRATED", "Secret Plat", None, False, platform="psn", grade="platinum"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        g_upd, r_upd = sync_steam_rarity_for_database(
            conn, data_dir=data_dir, rarity_fn=lambda aid, *, data_dir: pcts
        )
        assert (g_upd, r_upd) == (1, 3)

        rarest = build_achievements(conn, game_id=gid, sort="rarity")["catalog"]
        assert [a["title"] for a in rarest] == [
            "True Mastery",   # 0.8%
            "Shardbearer",    # 11.2%
            "First Step",     # 74.5%
            "Secret Plat",    # no %, falls back to grade platinum
        ]
        assert rarest[0]["rarity_percent"] == 0.8

        common = build_achievements(conn, game_id=gid, sort="common")["catalog"]
        assert [a["title"] for a in common[:3]] == [
            "First Step",     # 74.5%
            "Shardbearer",    # 11.2%
            "True Mastery",   # 0.8%
        ]
    finally:
        conn.close()


def test_four_platform_unified_tags_steam_psn_xbox_epic(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Cross-Platform RPG")
        for plat, title, achieved, grade in [
            ("steam", "Etoile Rising", False, None),
            ("psn", "Étoile Rising", True, "gold"),
            ("xbox", "Etoile Rising", False, None),
            ("epic", "Etoile Rising", False, None),
            ("psn", "True Platinum", False, "platinum"),
        ]:
            record_imported_achievements(
                conn,
                game_id=gid,
                items=[
                    ImportedAchievement(
                        key=f"{plat}_{title}",
                        title=title,
                        description=f"Desc on {plat}",
                        achieved=achieved,
                        unlocked_at=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc) if achieved else None,
                        platform=plat,
                        grade=grade,
                    )
                ],
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id=plat,
            )

        # 2 unified achievements total (not 5!): shared 4-platform achievement + PSN-only Platinum
        unified = build_achievements(conn, game_id=gid)
        assert unified["catalog_total"] == 2
        by_grade = {a["grade"]: a for a in unified["catalog"]}
        shared = by_grade["gold"]
        assert shared["platform"] == "psn"
        assert shared["platforms"] == ["psn", "steam", "xbox", "epic"]
        assert shared["unlocked_platforms"] == ["psn"]
        assert shared["unlocked"] is True

        plat_only = by_grade["platinum"]
        assert plat_only["platforms"] == ["psn"]
        assert plat_only["unlocked_platforms"] == []

        # Summary & recent_unlocks & live events all carry the unified platform tags (PSN primary)
        summary = build_summary(conn)
        assert summary["games"][0]["platforms"] == ["psn", "steam", "xbox", "epic"]
        assert summary["recent_unlocks"][0]["platforms"] == ["psn", "steam", "xbox", "epic"]
        assert summary["recent_unlocks"][0]["unlocked_platforms"] == ["psn"]

        evts = build_v1_events(conn)["events"]
        assert len(evts) == 1
        assert evts[0]["platforms"] == ["psn", "steam", "xbox", "epic"]
    finally:
        conn.close()


def test_watched_file_connector_unlock_merges_onto_catalog_card_with_cached_icon_and_rarity(
    tmp_path: Path,
) -> None:
    from achievement_tracker.watchers import FileWatchSpec, sync_file_watch_spec

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Drunken Goddess Reflux")
        # Existing locked Steam catalog with cached icon_path and rarity_percent
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement(
                    key="ACH_FIRST_TOAST",
                    title="First Toast",
                    description="Share a first toast.",
                    achieved=False,
                    platform="steam",
                    rarity_percent=12.4,
                ),
                ImportedAchievement(
                    key="ACH_99_ABV",
                    title="99 ABV",
                    description="Push a glass to 99 ABV.",
                    achieved=False,
                    platform="steam",
                    rarity_percent=3.1,
                ),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        # Simulate already-cached local icons on the Steam catalog rows
        conn.execute(
            "UPDATE achievements SET icon_path = 'steam/aaaaaaaaaaaaaaaaaaaaaaaa.jpg' WHERE key = 'ACH_FIRST_TOAST'"
        )
        conn.execute(
            "UPDATE achievements SET icon_path = 'steam/bbbbbbbbbbbbbbbbbbbbbbbb.jpg' WHERE key = 'ACH_99_ABV'"
        )
        conn.commit()

        # Watched local achievements.json unlocks ACH_FIRST_TOAST
        ach_json = tmp_path / "achievements.json"
        ach_json.write_text(
            json.dumps({"ACH_FIRST_TOAST": {"earned": True, "earned_time": 1734200000}}),
            encoding="utf-8",
        )
        spec = FileWatchSpec(id="dgr", game="Drunken Goddess Reflux", file_path=ach_json, format="json_map")
        synced = sync_file_watch_spec(conn, spec)
        assert synced is not None and synced[2].newly_unlocked == 1

        # Unified catalog must have 2 cards total (NOT 3!), with ACH_FIRST_TOAST unlocked via Connector,
        # carrying cached icon, rarity 12.4% (Very Rare -> 60 XP), and Steam platform tag!
        unified = build_achievements(conn, game_id=gid)
        assert unified["catalog_total"] == 2
        by_key = {a["key"]: a for a in unified["catalog"]}
        first = by_key["ACH_FIRST_TOAST"]
        assert first["unlocked"] is True
        assert first["source"] == "game_connector"
        assert first["verification_level"] == "connector_reported"
        assert first["icon"] == "/api/icons/steam/aaaaaaaaaaaaaaaaaaaaaaaa.jpg"
        assert first["rarity_percent"] == 12.4
        assert first["xp"] == 60
        assert first["platforms"] == ["steam"]

        summary = build_summary(conn)
        assert summary["games"][0]["achievement_total"] == 2
        assert summary["games"][0]["unlock_count"] == 1
        assert summary["games"][0]["platforms"] == ["steam"]
        assert summary["profile_score"]["total_xp"] == 60
        # 12.4% rarity -> derived Silver trophy grade (not double-counting XP!)
        assert first["grade"] == "silver"
        assert first["grade_inferred"] is True
        assert summary["trophy_grades"]["silver"] == 1
    finally:
        conn.close()


def test_steam_rarity_based_trophy_grading_preserves_official_psn_grades(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Phantom Blade Zero")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("S_GOLD", "No-Hit Boss", None, True, platform="steam", rarity_percent=4.2),
                ImportedAchievement("S_SILVER", "Blade Master", None, True, platform="steam", rarity_percent=18.5),
                ImportedAchievement("S_BRONZE", "First Blood", None, True, platform="steam", rarity_percent=62.0),
                ImportedAchievement("S_NONE", "Unrated Yet", None, False, platform="steam", rarity_percent=None),
                # Official PSN Bronze even with 2.0% rarity must NEVER be overwritten to Gold!
                ImportedAchievement("P_BRONZE", "Rare PSN Bronze", None, True, platform="psn", grade="bronze", rarity_percent=2.0),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        cat = {a["key"]: a for a in build_achievements(conn, game_id=gid)["catalog"]}
        assert (cat["S_GOLD"]["grade"], cat["S_GOLD"]["grade_inferred"]) == ("gold", True)
        assert (cat["S_SILVER"]["grade"], cat["S_SILVER"]["grade_inferred"]) == ("silver", True)
        assert (cat["S_BRONZE"]["grade"], cat["S_BRONZE"]["grade_inferred"]) == ("bronze", True)
        assert (cat["S_NONE"]["grade"], cat["S_NONE"]["grade_inferred"]) == (None, False)
        assert (cat["P_BRONZE"]["grade"], cat["P_BRONZE"]["grade_inferred"]) == ("bronze", False)

        # XP does not double-dip on inferred grades: S_GOLD (<5%) = 120 XP (not 270!)
        assert cat["S_GOLD"]["xp"] == 120
        assert cat["S_SILVER"]["xp"] == 35
        assert cat["S_BRONZE"]["xp"] == 15

        # Live event feed carries derived grades for tiered unlock sounds!
        evts = {e["key"]: e for e in build_v1_events(conn)["events"]}
        assert evts["S_GOLD"]["grade"] == "gold" and evts["S_GOLD"]["grade_inferred"] is True
        assert evts["S_SILVER"]["grade"] == "silver"
        assert evts["S_BRONZE"]["grade"] == "bronze"

        summary = build_summary(conn)
        assert summary["trophy_grades"] == {"platinum": 0, "gold": 1, "silver": 1, "bronze": 2}
    finally:
        conn.close()


def test_psn_primary_keeps_psn_icon_when_locked_and_sorts_psn_first(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Hollow Knight")
        # Import Steam FIRST (lower achievement IDs) with icon_locked_path
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("S_EXTRA", "Steam Only Trial", None, False, platform="steam"),
                ImportedAchievement("S_SHARED", "Falsehood", None, False, platform="steam"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        # Import PSN SECOND (higher achievement IDs) with official PSN trophy icons and Platinum
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("P_SHARED", "Falsehood", None, False, platform="psn", grade="bronze"),
                ImportedAchievement("P_PLAT", "Heart of Hallownest", None, False, platform="psn", grade="platinum"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        conn.execute(
            "UPDATE achievements SET icon_path = 'steam/111111111111111111111111.jpg', "
            "icon_locked_path = 'steam/222222222222222222222222.jpg' WHERE key = 'S_SHARED'"
        )
        conn.execute(
            "UPDATE achievements SET icon_path = 'psn/333333333333333333333333.png' WHERE key = 'P_SHARED'"
        )
        conn.commit()

        cat = build_achievements(conn, game_id=gid)["catalog"]
        # Default order puts PSN trophies (Platinum first!) ahead of unpaired Steam achievements
        assert [c["title"] for c in cat] == ["Heart of Hallownest", "Falsehood", "Steam Only Trial"]
        # Locked shared PSN+Steam card keeps PSN's own icon instead of borrowing Steam's icon_locked_path!
        shared = cat[1]
        assert shared["platform"] == "psn"
        assert shared["platforms"] == ["psn", "steam"]
        assert shared["icon"] == "/api/icons/psn/333333333333333333333333.png"
    finally:
        conn.close()


def test_default_game_sort_matches_psn_original_trophy_order(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Sekiro: Shadows Die Twice")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("psn_NPWR15587_00_0", "Sekiro", None, False, platform="psn", grade="platinum"),
                ImportedAchievement("psn_NPWR15587_00_1", "Man Without Equal", None, False, platform="psn", grade="gold"),
                ImportedAchievement(
                    "psn_NPWR15587_00_2",
                    "Revered Blade",
                    None,
                    True,
                    unlocked_at=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
                    platform="psn",
                    grade="bronze",
                ),
                ImportedAchievement("psn_NPWR15587_00_10", "Guardian Ape", None, False, platform="psn", grade="bronze"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        # Default order on a game matches PSN's original order (Platinum #0 -> #1 -> #2 unlocked -> #10)
        default_order = [a["title"] for a in build_achievements(conn, game_id=gid)["catalog"]]
        assert default_order == ["Sekiro", "Man Without Equal", "Revered Blade", "Guardian Ape"]

        # Explicit sort="recent" still puts unlocked items first!
        recent_order = [a["title"] for a in build_achievements(conn, game_id=gid, sort="recent")["catalog"]]
        assert recent_order[0] == "Revered Blade"
    finally:
        conn.close()


def test_ps4_and_ps5_multi_npwr_stacks_collapse_into_single_unified_trophies(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Assassin's Creed Valhalla")
        # PS4 trophy list (NPWR19842_00) — earned Bronze
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("psn_NPWR19842_00_0", "Viking Legend", "Win every trophy.", False, platform="psn", grade="platinum"),
                ImportedAchievement(
                    "psn_NPWR19842_00_1",
                    "The Saga Begins",
                    "Complete the Prologue.",
                    True,
                    unlocked_at=datetime(2025, 1, 10, 12, 0, tzinfo=timezone.utc),
                    platform="psn",
                    grade="bronze",
                ),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        # PS5 trophy list (NPWR20954_00) — both locked
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("psn_NPWR20954_00_0", "Viking Legend", "Win every trophy.", False, platform="psn", grade="platinum"),
                ImportedAchievement("psn_NPWR20954_00_1", "The Saga Begins", "Complete the Prologue.", False, platform="psn", grade="bronze"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        # Steam achievement — also locked
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("S_1", "The Saga Begins", "Complete the Prologue.", False, platform="steam"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )

        # Unified view collapses 5 raw rows -> 2 unique trophies (1 Platinum + 1 Bronze unlocked via PS4)
        unified = build_achievements(conn, game_id=gid)
        assert unified["catalog_total"] == 2
        by_t = {a["title"]: a for a in unified["catalog"]}
        assert by_t["Viking Legend"]["grade"] == "platinum"
        assert by_t["The Saga Begins"]["unlocked"] is True
        assert by_t["The Saga Begins"]["platforms"] == ["psn", "steam"]

        # Single-platform PSN filter also deduplicates the PS4 + PS5 stack!
        psn_only = build_achievements(conn, game_id=gid, platform="psn")
        assert psn_only["catalog_total"] == 2
    finally:
        conn.close()


def test_auto_derived_platinum_unlocks_on_verified_pc_mastery_and_rejects_self_reported(
    tmp_path: Path,
) -> None:
    from achievement_tracker.unlocks import manual_toggle_achievement_unlock, sync_derived_platinums

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Elden Ring Nightreign")
        # Import 1 locked PSN Platinum + 5 locked PSN non-Platinum trophies
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("psn_NPWR44031_00_0", "Nightreign", "Obtain all trophies.", False, platform="psn", grade="platinum"),
                ImportedAchievement("psn_NPWR44031_00_1", "First Dawn", "Defeat the first boss.", False, platform="psn", grade="bronze"),
                ImportedAchievement("psn_NPWR44031_00_2", "Second Dusk", "Defeat the second boss.", False, platform="psn", grade="bronze"),
                ImportedAchievement("psn_NPWR44031_00_3", "Third Eclipse", "Defeat the third boss.", False, platform="psn", grade="silver"),
                ImportedAchievement("psn_NPWR44031_00_4", "Fourth Citadel", "Defeat the fourth boss.", False, platform="psn", grade="silver"),
                ImportedAchievement("psn_NPWR44031_00_5", "Final Nightlord", "Defeat the Nightlord.", False, platform="psn", grade="gold"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        # Unlock 4 of 5 on Steam (verified) + keep 5th locked
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("S_1", "First Dawn", "Defeat the first boss.", True, platform="steam"),
                ImportedAchievement("S_2", "Second Dusk", "Defeat the second boss.", True, platform="steam"),
                ImportedAchievement("S_3", "Third Eclipse", "Defeat the third boss.", True, platform="steam"),
                ImportedAchievement("S_4", "Fourth Citadel", "Defeat the fourth boss.", True, platform="steam"),
                ImportedAchievement("S_5", "Final Nightlord", "Defeat the Nightlord.", False, platform="steam"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        # Self-reporting the 5th achievement MUST NOT unlock the derived Platinum (anti-cheese)
        fifth_id = int(conn.execute("SELECT id FROM achievements WHERE key = 'S_5'").fetchone()[0])
        manual_toggle_achievement_unlock(conn, fifth_id, unlocked=True)
        assert sync_derived_platinums(conn, game_id=gid) == []

        unified_before = {a["title"]: a for a in build_achievements(conn, game_id=gid)["catalog"]}
        assert unified_before["Nightreign"]["unlocked"] is False

        # Revert self-reported unlock and earn the 5th legitimately via Steam import -> Platinum auto-earns!
        manual_toggle_achievement_unlock(conn, fifth_id, unlocked=False)
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement(
                    "S_5",
                    "Final Nightlord",
                    "Defeat the Nightlord.",
                    True,
                    unlocked_at=datetime(2026, 6, 1, 18, 0, tzinfo=timezone.utc),
                    platform="steam",
                ),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )

        unified_after = {a["title"]: a for a in build_achievements(conn, game_id=gid)["catalog"]}
        plat = unified_after["Nightreign"]
        assert plat["unlocked"] is True
        assert plat["verification_level"] == "rule_derived"
        assert plat["grade"] == "platinum"
        assert plat["xp"] == 300

        summary = build_summary(conn)
        assert summary["trophy_grades"]["platinum"] == 1
        assert summary["profile_score"]["completed_games"] == 1

        evts = build_v1_events(conn)["events"]
        assert any(e["title"] == "Nightreign" and e["grade"] == "platinum" for e in evts)
    finally:
        conn.close()

