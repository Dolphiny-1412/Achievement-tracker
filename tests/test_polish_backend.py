from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from achievement_tracker.adapters import HttpResponse
from achievement_tracker.adapters.steam import _parse_schema
from achievement_tracker.cli import _sync_ended_steam_games, main as cli_main
from achievement_tracker.icons import cache_icons_for_database
from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.registry import (
    RegistryError,
    add_executable,
    add_game,
    canonical_title_key,
    find_duplicate_candidates,
    find_game,
    list_external_ids,
    list_games,
    list_rules,
    merge_games,
    set_external_id,
)
from achievement_tracker.unlocks import list_unlocks, record_imported_achievements


def test_blank_steam_icon_urls_are_ignored_in_schema_and_cleaned_in_cache(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    schema = {
        "game": {
            "availableGameStats": {
                "achievements": [
                    {
                        "name": "ACH_HK",
                        "displayName": "Brotherhood",
                        "description": "Defeat the Nailmasters.",
                        "icon": "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/367520/real.jpg",
                        "icongray": "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/367520/",
                    }
                ]
            }
        }
    }
    parsed = _parse_schema(schema)
    assert parsed["ACH_HK"][2] is not None
    assert parsed["ACH_HK"][3] is None

    # Already-stored trailing-slash URL in DB is cleaned up without counting as a failure
    gid = add_game(conn, "Hollow Knight", clock=clock)
    conn.execute(
        """
        INSERT INTO achievements (game_id, source, key, title, platform, icon_locked_url, created_at)
        VALUES (?, 'platform_import', 'ACH_HK', 'Brotherhood', 'steam',
                'https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/367520/',
                '2026-01-01T00:00:00.000Z')
        """,
        (gid,),
    )
    conn.commit()

    class NoCallFetcher:
        def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
            raise AssertionError(f"should not fetch blank directory URL: {url}")

    res = cache_icons_for_database(conn, cache_dir=tmp_path / "icons", fetcher=NoCallFetcher())
    assert res.failed == 0 and res.downloaded == 0
    row = conn.execute("SELECT icon_locked_url FROM achievements WHERE key = 'ACH_HK'").fetchone()
    assert row["icon_locked_url"] is None


def test_sync_ended_steam_games_imports_offline_unlocks_on_exit(
    conn: sqlite3.Connection, clock
) -> None:
    g_steam = add_game(conn, "Phantom Blade Zero", clock=clock)
    g_other = add_game(conn, "Lethal Company", clock=clock)
    set_external_id(conn, g_steam, "steam", "4115450", clock=clock)

    ts = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
    fake_items = [
        ImportedAchievement(
            key="ACH_001",
            title="The Heart's Journey",
            description="Escape.",
            achieved=True,
            unlocked_at=ts,
            platform="steam",
        )
    ]

    newly = _sync_ended_steam_games(
        conn, [g_steam, g_other], steam_reader=lambda aid: fake_items if aid == "4115450" else []
    )
    assert newly == 1
    assert len(list_unlocks(conn, game_id=g_steam)) == 1
    assert len(list_unlocks(conn, game_id=g_other)) == 0

    # Idempotent on second exit
    assert _sync_ended_steam_games(conn, [g_steam], steam_reader=lambda _aid: fake_items) == 0


def test_find_duplicates_and_transactional_merge_preserves_all_history(
    conn: sqlite3.Connection, clock
) -> None:
    assert canonical_title_key("Sekiro™: Shadows Die Twice") == canonical_title_key(
        "Sekiro: Shadows Die Twice"
    )

    pc_id = add_game(conn, "Sekiro: Shadows Die Twice", clock=clock)
    ps_id = add_game(conn, "Sekiro™: Shadows Die Twice", clock=clock)
    add_executable(conn, pc_id, process_name="sekiro.exe", clock=clock)
    add_executable(conn, ps_id, process_name="sekiro.exe", clock=clock)  # dup rule
    add_executable(conn, ps_id, install_dir=r"F:\Games\Sekiro", clock=clock)  # unique rule
    set_external_id(conn, pc_id, "steam", "814380", clock=clock)
    set_external_id(conn, ps_id, "psn", "NPWR15000_00", clock=clock)

    # One closed session on each
    conn.execute(
        """
        INSERT INTO sessions (game_id, started_at, ended_at, last_seen_at, end_reason)
        VALUES (?, '2026-01-01T10:00:00.000Z', '2026-01-01T11:00:00.000Z', '2026-01-01T11:00:00.000Z', 'process_exit'),
               (?, '2026-01-02T10:00:00.000Z', '2026-01-02T10:30:00.000Z', '2026-01-02T10:30:00.000Z', 'process_exit')
        """,
        (pc_id, ps_id),
    )
    conn.commit()

    # Overlapping tracker_auto 'first_launch' (PS has earlier timestamp!) + unique PSN trophy
    t_later = datetime(2026, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
    t_earlier = datetime(2026, 1, 1, 9, 0, 0, tzinfo=timezone.utc)
    record_imported_achievements(
        conn,
        game_id=pc_id,
        items=[ImportedAchievement(key="shared", title="Shared", description=None, achieved=True, unlocked_at=t_later, platform="steam")],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
        clock=clock,
    )
    record_imported_achievements(
        conn,
        game_id=ps_id,
        items=[
            ImportedAchievement(key="shared", title="Shared", description="Better desc", achieved=True, unlocked_at=t_earlier, platform="psn"),
            ImportedAchievement(key="psn_plat", title="Sekiro", description="All trophies", achieved=True, unlocked_at=t_later, platform="psn", grade="platinum"),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="psn",
        clock=clock,
    )

    dups = find_duplicate_candidates(conn)
    assert len(dups) == 1 and {g.id for g in dups[0]} == {pc_id, ps_id}

    res = merge_games(conn, ps_id, pc_id)
    assert res.sessions_moved == 1
    assert res.achievements_moved == 1
    assert res.achievements_deduped == 1
    assert res.rules_moved == 1  # duplicate sekiro.exe skipped, install_dir moved
    assert res.external_ids_moved == 1

    # Only pc_id remains, and old PS title resolves via alias
    assert [g.id for g in list_games(conn)] == [pc_id]
    assert find_game(conn, "Sekiro™: Shadows Die Twice").id == pc_id
    assert {e.platform for e in list_external_ids(conn, pc_id)} == {"steam", "psn"}
    assert len(list_rules(conn, pc_id)) == 2
    assert conn.execute("SELECT count(*) FROM sessions WHERE game_id = ?", (pc_id,)).fetchone()[0] == 2

    unlocks = {u.key: u for u in list_unlocks(conn, game_id=pc_id)}
    assert set(unlocks.keys()) == {"shared", "psn_plat"}
    # Earliest unlock timestamp was preserved during deduplication
    assert unlocks["shared"].unlocked_at.startswith("2026-01-01T09:00:00")
    assert unlocks["shared"].description == "Better desc"


def test_merge_games_refuses_self_or_dual_active_sessions(
    conn: sqlite3.Connection, clock
) -> None:
    g1 = add_game(conn, "Game A", clock=clock)
    g2 = add_game(conn, "Game B", clock=clock)
    with pytest.raises(RegistryError, match="itself"):
        merge_games(conn, g1, g1)

    conn.execute(
        """
        INSERT INTO sessions (game_id, started_at, last_seen_at)
        VALUES (?, '2026-01-01T10:00:00.000Z', '2026-01-01T10:05:00.000Z'),
               (?, '2026-01-01T10:00:00.000Z', '2026-01-01T10:05:00.000Z')
        """,
        (g1, g2),
    )
    conn.commit()
    with pytest.raises(RegistryError, match="active session"):
        merge_games(conn, g1, g2)


def test_cli_find_duplicates_and_merge_games(conn, db_path: Path, capsys) -> None:
    g1 = add_game(conn, "Elden Ring")
    g2 = add_game(conn, "ELDEN RING™")
    assert cli_main(["--db", str(db_path), "find-duplicates"]) == 0
    assert "duplicate group:" in capsys.readouterr().out

    assert cli_main(["--db", str(db_path), "merge-games", str(g2), str(g1)]) == 0
    out = capsys.readouterr().out
    assert "merged" in out
    assert [g.id for g in list_games(conn)] == [g1]
