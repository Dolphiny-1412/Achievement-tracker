"""Tests for HoYoLAB (Genshin + HSR + ZZZ), Xbox/Game Pass adapter, RoR2/StS/Brotato saves, and v22 Ratings & Notes."""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from achievement_tracker.adapters import HttpResponse
from achievement_tracker.adapters.hoyolab import (
    load_hoyolab_all_state,
    sync_hoyolab_all_summaries,
)
from achievement_tracker.adapters.xbox import (
    fetch_xbox_account,
    fetch_xbox_title_achievements,
    fetch_xbox_titles,
    sync_xbox_account,
)
from achievement_tracker.credentials import MemoryCredentialStore
from achievement_tracker.db import open_database, schema_version
from achievement_tracker.friends import (
    compare_with_friend,
    export_profile_snapshot,
    import_friend_snapshot,
)
from achievement_tracker.game_saves import (
    discover_brotato_saves,
    discover_ror2_saves,
    discover_slay_the_spire_saves,
    parse_brotato_saves,
    parse_ror2_saves,
    parse_slay_the_spire_saves,
    sync_known_game_saves,
)
from achievement_tracker.plugins import PluginDisabledError, set_plugin_enabled
from achievement_tracker.registry import (
    RegistryError,
    add_game,
    merge_games,
    set_external_id,
    set_game_rating_and_notes,
)
from achievement_tracker.server import make_server


class _FakeFetcher:
    def __init__(self, responses: dict[str, tuple[int, dict]]) -> None:
        self._responses = responses
        self.calls: list[str] = []

    def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
        self.calls.append(url)
        for needle, (status, body) in self._responses.items():
            if needle in url:
                return HttpResponse(status=status, body=json.dumps(body).encode("utf-8"))
        return HttpResponse(status=404, body=b"{}")


# -- 1. HoYoLAB Multi-Game Battle Chronicle (ZZZ + Genshin + HSR) -------------


def test_hoyolab_syncs_zzz_genshin_and_hsr_together(tmp_path: Path) -> None:
    set_plugin_enabled(tmp_path, "hoyolab", True)
    fetcher = _FakeFetcher(
        {
            "getGameRecordCard": (
                200,
                {
                    "retcode": 0,
                    "data": {
                        "list": [
                            {
                                "game_id": 8,
                                "game_role_id": "1500112233",
                                "region": "prod_gf_eu",
                                "nickname": "ProxyDolph",
                                "level": 56,
                                "data": [
                                    {"name": "Achievements", "value": "342"},
                                    {"name": "Active Days", "value": "110"},
                                    {"name": "Agents", "value": "24"},
                                    {"name": "Bangboo", "value": "16"},
                                ],
                            },
                            {
                                "game_id": 2,
                                "game_role_id": "700123456",
                                "region": "os_euro",
                                "nickname": "TravelerDolph",
                                "level": 60,
                                "data": [
                                    {"name": "Achievements", "value": "1120"},
                                    {"name": "Days Active", "value": "740"},
                                    {"name": "Characters", "value": "68"},
                                    {"name": "Spiral Abyss", "value": "12-3"},
                                ],
                            },
                            {
                                "game_id": 6,
                                "game_role_id": "701998877",
                                "region": "prod_official_eur",
                                "nickname": "TrailblazerDolph",
                                "level": 70,
                                "data": [
                                    {"name": "Achievements Unlocked", "value": "615"},
                                    {"name": "Days Active", "value": "320"},
                                    {"name": "Characters", "value": "42"},
                                ],
                            },
                        ]
                    },
                },
            ),
            "/genshin/api/index": (
                200,
                {
                    "retcode": 0,
                    "data": {
                        "stats": {
                            "achievement_number": 1145,
                            "active_day_number": 745,
                            "avatar_number": 69,
                            "spiral_abyss": "12-3",
                            "common_chest_number": 500,
                            "exquisite_chest_number": 300,
                            "precious_chest_number": 100,
                            "luxurious_chest_number": 50,
                        }
                    },
                },
            ),
            "/hkrpg/api/index": (
                200,
                {
                    "retcode": 0,
                    "data": {
                        "stats": {
                            "achievement_num": 622,
                            "active_days": 325,
                            "avatar_num": 43,
                            "abyss_process": "12/12",
                        }
                    },
                },
            ),
            "/zzz/index": (
                200,
                {
                    "retcode": 0,
                    "data": {
                        "stats": {
                            "achievement_count": 350,
                            "active_days": 112,
                            "avatar_num": 25,
                            "buddy_num": 17,
                            "world_level_name": "Proxy Legend",
                        }
                    },
                },
            ),
        }
    )

    clock = lambda: datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    res = sync_hoyolab_all_summaries(
        data_dir=tmp_path,
        ltuid="12345",
        ltoken="v2_secret_token",
        fetcher=fetcher,
        clock=clock,
    )
    assert set(res["games_synced"]) == {"zzz", "genshin", "hsr"}
    sums = res["summaries"]
    assert sums["zzz"]["achievement_count"] == 350
    assert sums["genshin"]["adventure_rank"] == 60
    assert sums["genshin"]["achievement_count"] == 1145
    assert sums["genshin"]["chests_count"] == 950
    assert sums["genshin"]["spiral_abyss"] == "12-3"
    assert sums["hsr"]["trailblaze_level"] == 70
    assert sums["hsr"]["achievement_count"] == 622
    assert sums["hsr"]["forgotten_hall"] == "12/12"

    loaded = load_hoyolab_all_state(tmp_path)
    assert loaded["genshin"]["nickname"] == "TravelerDolph"
    assert loaded["hsr"]["nickname"] == "TrailblazerDolph"
    assert loaded["zzz"]["nickname"] == "ProxyDolph"


# -- 2. Xbox / PC Game Pass Read-Only Adapter (OpenXBL) -----------------------


def test_xbox_requires_enabled_plugin(tmp_path: Path) -> None:
    conn = open_database(tmp_path / "tracker.db")
    try:
        with pytest.raises(PluginDisabledError):
            sync_xbox_account(conn, api_key="test-key", data_dir=tmp_path)
    finally:
        conn.close()


def test_xbox_sync_unifies_existing_game_and_creates_console_title(tmp_path: Path) -> None:
    set_plugin_enabled(tmp_path, "xbox", True)
    conn = open_database(tmp_path / "tracker.db")
    existing_gid = add_game(conn, "Hollow Knight")
    fetcher = _FakeFetcher(
        {
            "/api/v2/account": (
                200,
                {
                    "profileUsers": [
                        {
                            "id": "2535412345678901",
                            "settings": [
                                {"id": "ModernGamertag", "value": "DolphXbox"},
                            ],
                        }
                    ]
                },
            ),
            "/api/v2/achievements/title/1001": (
                200,
                {
                    "achievements": [
                        {
                            "id": "1",
                            "name": "Charmed",
                            "description": "Acquire your first Charm",
                            "lockedDescription": "Acquire your first Charm",
                            "isSecret": False,
                            "progressState": "Achieved",
                            "progression": {
                                "timeUnlocked": "2026-05-01T14:30:00.1234567Z",
                                "requirements": [{"current": "1", "target": "1"}],
                            },
                            "mediaAssets": [
                                {"type": "Icon", "url": "http://images-eds.xboxlive.com/image?id=abc"}
                            ],
                            "rewards": [{"type": "Gamerscore", "value": "15"}],
                            "rarity": {"currentPercentage": 48.2},
                        },
                        {
                            "id": "2",
                            "name": "True Hunter",
                            "description": "Receive the Hunter's Mark",
                            "lockedDescription": "Secret achievement",
                            "isSecret": True,
                            "progressState": "InProgress",
                            "progression": {
                                "timeUnlocked": "0001-01-01T00:00:00.0000000Z",
                                "requirements": [{"current": "12", "target": "100"}],
                            },
                            "rewards": [{"type": "Gamerscore", "value": "50"}],
                            "rarity": {"currentPercentage": 3.4},
                        },
                    ]
                },
            ),
            "/api/v2/achievements/title/2002": (
                200,
                {
                    "achievements": [
                        {
                            "id": "10",
                            "name": "First Horizon",
                            "description": "Arrive at the festival",
                            "isSecret": False,
                            "progressState": "Achieved",
                            "progression": {"timeUnlocked": "2026-05-02T10:00:00Z"},
                            "rewards": [{"type": "Gamerscore", "value": "20"}],
                        }
                    ]
                },
            ),
            "/api/v2/achievements": (
                200,
                {
                    "titles": [
                        {
                            "titleId": "1001",
                            "name": "Hollow Knight",
                            "displayImage": "https://store-images.s-microsoft.com/image/hk.png",
                            "devices": ["PC", "XboxSeries"],
                            "achievement": {"currentAchievements": 1, "totalAchievements": 2},
                        },
                        {
                            "titleId": "2002",
                            "name": "Forza Horizon 5",
                            "displayImage": "https://store-images.s-microsoft.com/image/fh5.png",
                            "devices": ["XboxSeries"],
                            "achievement": {"currentAchievements": 1, "totalAchievements": 1},
                        },
                    ]
                },
            ),
        }
    )

    try:
        xuid, gt = fetch_xbox_account(api_key="xbl-key", data_dir=tmp_path, fetcher=fetcher)
        assert xuid == "2535412345678901"
        assert gt == "DolphXbox"

        titles = fetch_xbox_titles(api_key="xbl-key", data_dir=tmp_path, fetcher=fetcher)
        assert len(titles) == 2

        items = fetch_xbox_title_achievements(
            api_key="xbl-key", title_id="1001", data_dir=tmp_path, fetcher=fetcher
        )
        assert len(items) == 2
        assert items[0].achieved is True
        assert items[0].icon_url == "https://images-eds.xboxlive.com/image?id=abc"
        assert items[0].rarity_percent == 48.2
        assert items[1].achieved is False
        assert items[1].unlocked_at is None
        assert items[1].is_hidden is True
        assert items[1].progress_current == 12.0
        assert items[1].progress_target == 100.0

        summary = sync_xbox_account(
            conn, api_key="xbl-key", data_dir=tmp_path, fetcher=fetcher
        )
        assert summary.gamertag == "DolphXbox"
        assert summary.titles_synced == 2
        assert summary.games_created == 1  # Hollow Knight matched existing; Forza created
        assert summary.newly_unlocked == 2

        # Verify Hollow Knight got unified rather than duplicated
        hk_rows = conn.execute(
            "SELECT id FROM games WHERE name = 'Hollow Knight'"
        ).fetchall()
        assert len(hk_rows) == 1
        assert int(hk_rows[0]["id"]) == existing_gid
    finally:
        conn.close()


# -- 3. Risk of Rain 2, Slay the Spire, and Brotato Direct Save Trackers ------


def test_ror2_slay_the_spire_and_brotato_save_parsers(tmp_path: Path) -> None:
    # Risk of Rain 2 XML
    ror_dir = tmp_path / "ror2"
    ror_dir.mkdir()
    ror_xml = ror_dir / "profile1.xml"
    ror_xml.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<UserProfile>
  <name>Dolph</name>
  <achievementsList>CompleteThreeStages KillBossQuickly FindUniqueNewtStatues</achievementsList>
  <stats>
    <stat name="totalTimeAlive">7200.5</stat>
  </stats>
</UserProfile>
""",
        encoding="utf-8",
    )
    ror_files = discover_ror2_saves(search_roots=[ror_dir])
    assert ror_files == [ror_xml]
    ror_items, ror_secs = parse_ror2_saves(ror_files)
    assert {it.key for it in ror_items} == {
        "CompleteThreeStages",
        "KillBossQuickly",
        "FindUniqueNewtStatues",
    }
    assert ror_secs == pytest.approx(7200.5)

    # Slay the Spire JSON
    sts_dir = tmp_path / "sts_prefs"
    sts_dir.mkdir()
    sts_ach = sts_dir / "STSAchievements"
    sts_ach.write_text(
        json.dumps({"RUBY": "true", "EMERALD": "true", "ASCEND_20": "false"}),
        encoding="utf-8",
    )
    (sts_dir / "STSDataIronclad").write_text(json.dumps({"PLAYTIME": "5400"}), encoding="utf-8")
    sts_files = discover_slay_the_spire_saves(search_roots=[sts_dir])
    assert sts_files == [sts_ach]
    sts_items, sts_secs = parse_slay_the_spire_saves(sts_files)
    assert {it.key for it in sts_items} == {"RUBY", "EMERALD"}
    assert sts_secs == pytest.approx(5400.0)

    # Brotato JSON
    bro_dir = tmp_path / "brotato" / "123456"
    bro_dir.mkdir(parents=True)
    bro_save = bro_dir / "save.json"
    bro_save.write_text(
        json.dumps(
            {
                "challenges_completed": ["chal_well_rounded", "chal_brawler", "chal_crazy"],
            }
        ),
        encoding="utf-8",
    )
    bro_files = discover_brotato_saves(search_roots=[tmp_path / "brotato"])
    assert bro_files == [bro_save]
    bro_items, _ = parse_brotato_saves(bro_files)
    assert {it.key for it in bro_items} == {"chal_well_rounded", "chal_brawler", "chal_crazy"}
    assert next(it.title for it in bro_items if it.key == "chal_well_rounded") == "Well Rounded"


# -- 4. Schema v22 Personal Game Ratings (1-10) & Notes + Friend Compare ------


def test_schema_v22_ratings_notes_merge_and_friend_compare(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        assert schema_version(conn) >= 22
        gid1 = add_game(conn, "Elden Ring")
        gid2 = add_game(conn, "Elden Ring Duplicate")
        set_external_id(conn, gid1, "steam", "1245620")

        # Validation
        with pytest.raises(RegistryError):
            set_game_rating_and_notes(conn, gid1, rating=11)
        with pytest.raises(RegistryError):
            set_game_rating_and_notes(conn, gid1, rating=0)

        # Save rating + notes on duplicate, then merge into target lacking them -> preserved!
        r, n = set_game_rating_and_notes(
            conn, gid2, rating=10, notes="Masterpiece — beat Malenia solo!"
        )
        assert r == 10
        assert n == "Masterpiece — beat Malenia solo!"

        merge_games(conn, gid2, gid1)
        row = conn.execute(
            "SELECT user_rating, user_notes FROM games WHERE id = ?", (gid1,)
        ).fetchone()
        assert row["user_rating"] == 10
        assert row["user_notes"] == "Masterpiece — beat Malenia solo!"

        # Export & Friend Compare carry ratings side-by-side
        # Seed 1 session so game appears in snapshot
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, last_seen_at, ended_at, end_reason) VALUES (?, ?, ?, ?, ?)",
            (gid1, "2026-05-01T10:00:00.000Z", "2026-05-01T12:00:00.000Z", "2026-05-01T12:00:00.000Z", "process_exit"),
        )
        conn.commit()
        snap = export_profile_snapshot(conn, display_name="Dolph")
        assert snap["games"][0]["user_rating"] == 10

        friend_snap = json.loads(json.dumps(snap))
        friend_snap["display_name"] = "Alex"
        friend_snap["games"][0]["user_rating"] = 9
        fp = import_friend_snapshot(conn, friend_snap)
        cmp = compare_with_friend(conn, fp.id)
        assert len(cmp["mutual_games"]) == 1
        assert cmp["mutual_games"][0]["my_rating"] == 10
        assert cmp["mutual_games"][0]["friend_rating"] == 9
    finally:
        conn.close()


def test_server_set_game_review_endpoint(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "Sekiro")
    conn.close()

    server = make_server(db_path, port=0, credential_store=MemoryCredentialStore())
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        csrf = json.loads(urllib.request.urlopen(f"{base}/api/csrf").read().decode())["csrf_token"]

        req = urllib.request.Request(
            f"{base}/api/actions/set-game-review",
            data=json.dumps(
                {"game_id": gid, "rating": 9, "notes": "Best combat ever made."}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            method="POST",
        )
        res = json.loads(urllib.request.urlopen(req).read().decode())
        assert res["ok"] is True
        assert res["user_rating"] == 9
        assert res["user_notes"] == "Best combat ever made."

        summary = json.loads(urllib.request.urlopen(f"{base}/api/summary").read().decode())
        sekiro = next(g for g in summary["games"] if g["id"] == gid)
        assert sekiro["user_rating"] == 9
        assert sekiro["user_notes"] == "Best combat ever made."

        # Clear rating while keeping notes
        req2 = urllib.request.Request(
            f"{base}/api/actions/set-game-review",
            data=json.dumps({"game_id": gid, "rating": None}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            method="POST",
        )
        res2 = json.loads(urllib.request.urlopen(req2).read().decode())
        assert res2["user_rating"] is None
        assert res2["user_notes"] == "Best combat ever made."
    finally:
        server.shutdown()
        server.server_close()
