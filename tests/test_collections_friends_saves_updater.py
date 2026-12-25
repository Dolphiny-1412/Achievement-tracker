"""End-to-end tests for Collections, Almost Platinum, Friend Compare, Game Saves, Sound Packs, Hero Banners, and Portable Updater."""

from __future__ import annotations

import base64
import json
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from achievement_tracker.collections import (
    CollectionError,
    create_collection,
    delete_collection,
    list_collections,
    set_game_collections,
)
from achievement_tracker.db import open_database
from achievement_tracker.friends import (
    FriendSnapshotError,
    compare_with_friend,
    delete_friend_profile,
    export_profile_snapshot,
    import_friend_snapshot,
    list_friend_profiles,
)
from achievement_tracker.game_icons import (
    clear_game_hero,
    save_custom_game_hero,
    sync_game_icons,
)
from achievement_tracker.game_saves import (
    parse_celeste_saves,
    parse_cuphead_saves,
    parse_stardew_saves,
    parse_vampire_survivors_saves,
    sync_known_game_saves,
)
from achievement_tracker.notifications import synthesize_trophy_chime_wav
from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.portable import (
    PortableBuildError,
    build_portable_bundle,
    import_portable_data,
)
from achievement_tracker.registry import (
    add_executable,
    add_game,
    merge_games,
    set_external_id,
    set_game_hidden,
)
from achievement_tracker.server import build_summary, make_server
from achievement_tracker.settings import VALID_SOUND_PACKS, load_user_settings, save_user_settings
from achievement_tracker.unlocks import record_imported_achievements

# 1x1 valid PNG
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2S8AAAAASUVORK5CYII="
)


def _fixed_clock() -> datetime:
    return datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _seed_game_with_achievements(
    conn,
    name: str,
    total: int,
    unlocked: int,
    *,
    steam_appid: str | None = None,
) -> int:
    gid = add_game(conn, name, clock=_fixed_clock)
    if steam_appid:
        set_external_id(conn, gid, "steam", steam_appid, clock=_fixed_clock)
    items = [
        ImportedAchievement(
            key=f"ach_{i}",
            title=f"{name} Trophy #{i}",
            description=f"Earn trophy #{i}",
            achieved=(i < unlocked),
            unlocked_at=_fixed_clock() if i < unlocked else None,
            platform="steam",
            grade="gold" if i == 0 else "bronze",
            rarity_percent=5.0 + i * 2.0,
        )
        for i in range(total)
    ]
    record_imported_achievements(
        conn,
        game_id=gid,
        items=items,
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
        clock=_fixed_clock,
    )
    return gid


# -- 1. Collections & Almost Platinum -----------------------------------------


def test_collections_crud_merge_and_almost_platinum(tmp_path: Path) -> None:
    conn = open_database(tmp_path / "tracker.db")
    try:
        g1 = _seed_game_with_achievements(conn, "Hollow Knight", total=10, unlocked=8, steam_appid="367520")
        g2 = _seed_game_with_achievements(conn, "Hades", total=20, unlocked=19, steam_appid="1145360")
        g3 = _seed_game_with_achievements(conn, "Duplicate HK", total=5, unlocked=0)
        _seed_game_with_achievements(conn, "Early Game", total=10, unlocked=2)

        c_coop = create_collection(conn, "Platinum Hunt", color="gold", clock=_fixed_clock)
        c_fav = create_collection(conn, "Favorites", color="emerald", clock=_fixed_clock)

        with pytest.raises(CollectionError):
            create_collection(conn, "platinum hunt")

        set_game_collections(conn, g1, [c_coop.id], clock=_fixed_clock)
        set_game_collections(conn, g3, [c_fav.id], clock=_fixed_clock)

        summary = build_summary(conn, clock=_fixed_clock)
        assert len(summary["collections"]) == 2
        g1_entry = next(g for g in summary["games"] if g["id"] == g1)
        assert g1_entry["collection_ids"] == [c_coop.id]

        # Almost Platinum includes 1-5 left: Hades (1 left) first, Hollow Knight (2 left) second
        ap = summary["almost_platinum"]
        assert [x["id"] for x in ap] == [g2, g1]
        assert ap[0]["remaining"] == 1
        assert ap[1]["remaining"] == 2

        # Merging g3 into g1 preserves g3's Favorites membership!
        merge_games(conn, g3, g1)
        cols_after = {c.name: c.game_ids for c in list_collections(conn)}
        assert g1 in cols_after["Platinum Hunt"]
        assert g1 in cols_after["Favorites"]

        deleted = delete_collection(conn, c_fav.id)
        assert deleted == "Favorites"
        assert len(list_collections(conn)) == 1
    finally:
        conn.close()


# -- 2. Friend Profile Export, Import & Head-to-Head Compare ------------------


def test_friend_snapshot_privacy_and_compare(tmp_path: Path) -> None:
    my_dir = tmp_path / "me"
    fr_dir = tmp_path / "friend"
    my_dir.mkdir()
    fr_dir.mkdir()
    save_user_settings(my_dir, {"profile_name": "Dolph"})
    save_user_settings(fr_dir, {"profile_name": "Alex"})

    my_conn = open_database(my_dir / "tracker.db")
    fr_conn = open_database(fr_dir / "tracker.db")
    try:
        g_er_me = _seed_game_with_achievements(my_conn, "Elden Ring", total=10, unlocked=8, steam_appid="1245620")
        add_executable(my_conn, g_er_me, install_dir=r"D:\SecretGames\EldenRing", clock=_fixed_clock)
        g_hidden = _seed_game_with_achievements(my_conn, "Secret Hidden App", total=5, unlocked=5)
        set_game_hidden(my_conn, g_hidden, True)

        _seed_game_with_achievements(fr_conn, "Elden Ring", total=10, unlocked=5, steam_appid="1245620")
        _seed_game_with_achievements(fr_conn, "Cuphead", total=10, unlocked=10, steam_appid="268910")

        my_snap = export_profile_snapshot(my_conn, data_dir=my_dir, clock=_fixed_clock)
        raw_text = json.dumps(my_snap)
        # Zero local paths, zero hidden games, zero secrets!
        assert "SecretGames" not in raw_text
        assert "Secret Hidden App" not in raw_text
        assert my_snap["display_name"] == "Dolph"

        fr_snap = export_profile_snapshot(fr_conn, data_dir=fr_dir, clock=_fixed_clock)
        imported = import_friend_snapshot(my_conn, fr_snap, clock=_fixed_clock)
        assert imported.display_name == "Alex"
        assert len(list_friend_profiles(my_conn)) == 1

        cmp = compare_with_friend(my_conn, imported.id, data_dir=my_dir, clock=_fixed_clock)
        assert cmp["mutual_summary"]["mutual_games_count"] == 1
        assert cmp["mutual_summary"]["me_leads"] == 1
        mg = cmp["mutual_games"][0]
        assert mg["name"] == "Elden Ring"
        assert mg["my_unlocked"] == 8
        assert mg["friend_unlocked"] == 5
        assert mg["leader"] == "me"
        assert len(mg["only_me_sample"]) == 3

        with pytest.raises(FriendSnapshotError):
            import_friend_snapshot(my_conn, {"snapshot_version": 999})

        assert delete_friend_profile(my_conn, imported.id) == "Alex"
        assert list_friend_profiles(my_conn) == []
    finally:
        my_conn.close()
        fr_conn.close()


# -- 3. Direct Read-Only Save-File Trackers (Stardew, VS, Cuphead, Celeste) ---


def test_known_game_save_parsers_and_db_sync(tmp_path: Path, monkeypatch) -> None:
    # Stardew Valley XML
    sd_farm = tmp_path / "appdata" / "StardewValley" / "Saves" / "GreenFarm_12345"
    sd_farm.mkdir(parents=True)
    (sd_farm / "GreenFarm_12345").write_text(
        "<SaveGame><player><millisecondsPlayed>7200000</millisecondsPlayed>"
        "<achievements><int>0</int><int>1</int><int>46</int></achievements></player></SaveGame>",
        encoding="utf-8",
    )
    sd_items, sd_secs = parse_stardew_saves([sd_farm / "GreenFarm_12345"])
    assert {i.key for i in sd_items} == {"Achievement_Greenhorn", "Achievement_Cowpoke", "Achievement_Perfection"}
    assert sd_secs == pytest.approx(7200.0)

    # Vampire Survivors JSON
    vs_dir = tmp_path / "appdata" / "Vampire_Survivors" / "saves"
    vs_dir.mkdir(parents=True)
    (vs_dir / "SaveData.sav").write_text(
        json.dumps({"UnlockedAchievements": ["Survive1Minute", "Level5"], "TotalPlayTime": 1800}),
        encoding="utf-8",
    )
    vs_items, vs_secs = parse_vampire_survivors_saves([vs_dir / "SaveData.sav"])
    assert {i.key for i in vs_items} == {"Level5", "Survive1Minute"}
    assert vs_secs == pytest.approx(1800.0)

    # Cuphead JSON
    ch_dir = tmp_path / "appdata" / "Cuphead"
    ch_dir.mkdir(parents=True)
    (ch_dir / "cuphead_player_data_v1_slot_0.sav").write_text(
        json.dumps(
            {
                "levelDataManager": {
                    "levelObjects": [
                        {"levelID": "1075122555", "completed": True, "grade": 12, "difficultyBeaten": 2},
                        {"levelID": "1075122554", "completed": True, "grade": 10, "difficultyBeaten": 1},
                    ]
                },
                "statictics": {"playerOne": {"numParriesInRow": 6}},
            }
        ),
        encoding="utf-8",
    )
    ch_items, _ = parse_cuphead_saves([ch_dir / "cuphead_player_data_v1_slot_0.sav"])
    ch_done = {i.key for i in ch_items if i.achieved}
    assert {"TakingNames", "SwingYouSinner", "CasinoNight", "BeatTheDevilAtHisOwnGame", "PutOnAShow", "ParryPerformance"} <= ch_done

    # Celeste XML
    cel_dir = tmp_path / "celeste_install"
    (cel_dir / "Saves").mkdir(parents=True)
    (cel_dir / "Saves" / "0.celeste").write_text(
        '<SaveData><Time>36000000000</Time><TotalStrawberries>85</TotalStrawberries>'
        '<Areas><AreaStats ID="1"><Modes><AreaModeStats Completed="true"/></Modes></AreaStats>'
        '<AreaStats ID="7"><Modes><AreaModeStats Completed="true"/></Modes></AreaStats></Areas></SaveData>',
        encoding="utf-8",
    )
    cel_items, cel_secs = parse_celeste_saves([cel_dir / "Saves" / "0.celeste"])
    assert cel_secs == pytest.approx(3600.0)
    cel_done = {i.title for i in cel_items if i.achieved}
    assert {"Forsaken", "Celeste", "Strawberry Picker", "Strawberry Collector"} <= cel_done

    # Full DB sync via monkeypatched APPDATA
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    conn = open_database(tmp_path / "tracker.db")
    try:
        g_sd = add_game(conn, "Stardew Valley", clock=_fixed_clock)
        set_external_id(conn, g_sd, "steam", "413150", clock=_fixed_clock)
        g_vs = add_game(conn, "Vampire Survivors", clock=_fixed_clock)
        set_external_id(conn, g_vs, "steam", "1794680", clock=_fixed_clock)
        g_ch = add_game(conn, "Cuphead", clock=_fixed_clock)
        set_external_id(conn, g_ch, "steam", "268910", clock=_fixed_clock)
        g_cel = add_game(conn, "Celeste", clock=_fixed_clock)
        set_external_id(conn, g_cel, "steam", "504230", clock=_fixed_clock)
        add_executable(conn, g_cel, install_dir=str(cel_dir), clock=_fixed_clock)

        results = sync_known_game_saves(conn, clock=_fixed_clock)
        assert {r.game_key for r in results} == {"stardew_valley", "vampire_survivors", "cuphead", "celeste"}
        assert all(r.newly_unlocked >= 2 for r in results)
    finally:
        conn.close()


# -- 4. Sound Packs & Custom Hero Banners -------------------------------------


def test_sound_packs_and_custom_hero_banner(tmp_path: Path) -> None:
    saved = save_user_settings(tmp_path, {"sound_pack": "retro"})
    assert saved.sound_pack == "retro"
    assert load_user_settings(tmp_path).sound_pack == "retro"
    # Invalid sound pack is strictly rejected
    with pytest.raises(ValueError):
        save_user_settings(tmp_path, {"sound_pack": "not-a-pack"})

    wav_by_pack = {}
    for pack in sorted(VALID_SOUND_PACKS):
        wav = synthesize_trophy_chime_wav("gold", pack=pack)
        assert wav.startswith(b"RIFF")
        assert b"WAVE" in wav[:16]
        assert len(wav) > 4000
        wav_by_pack[pack] = wav
    # Each pack should generate a distinct audio waveform
    assert len(set(wav_by_pack.values())) == len(VALID_SOUND_PACKS)

    # Sound volume slider validation & PCM scaling (0 = silent, 25 < 100)
    import struct

    sv = save_user_settings(tmp_path, {"sound_volume": 25})
    assert sv.sound_volume == 25
    with pytest.raises(ValueError):
        save_user_settings(tmp_path, {"sound_volume": 150})
    wav_0 = synthesize_trophy_chime_wav("gold", pack="classic", volume=0)
    wav_25 = synthesize_trophy_chime_wav("gold", pack="classic", volume=25)
    wav_100 = synthesize_trophy_chime_wav("gold", pack="classic", volume=100)
    peak = lambda w: max(abs(x) for x in struct.unpack(f"<{len(w[44:]) // 2}h", w[44:]))
    assert peak(wav_0) == 0
    assert 0 < peak(wav_25) < peak(wav_100)

    # Custom hero banner + clear sentinel preserved by sync_game_icons
    conn = open_database(tmp_path / "tracker.db")
    icons_dir = tmp_path / "cache" / "icons"
    try:
        gid = add_game(conn, "Banner Test Game", clock=_fixed_clock)
        rel = save_custom_game_hero(conn, gid, _TINY_PNG, cache_dir=icons_dir)
        assert (icons_dir / rel).is_file()
        assert conn.execute("SELECT hero_path FROM games WHERE id = ?", (gid,)).fetchone()[0] == rel

        clear_game_hero(conn, gid)
        assert conn.execute("SELECT hero_path FROM games WHERE id = ?", (gid,)).fetchone()[0] == "none"

        summary = build_summary(conn, clock=_fixed_clock)
        entry = next(g for g in summary["games"] if g["id"] == gid)
        assert entry["hero_icon"] is None

        # sync_game_icons respects the "none" sentinel and does not clobber it
        sync_game_icons(conn, cache_dir=icons_dir, download_remote=False)
        assert conn.execute("SELECT hero_path FROM games WHERE id = ?", (gid,)).fetchone()[0] == "none"
    finally:
        conn.close()


# -- 5. Painless Portable Updater & HTTP API Round-Trip -----------------------


def test_portable_updater_and_bundle_script(tmp_path: Path) -> None:
    bundle = tmp_path / "new-bundle"
    build_portable_bundle(bundle)
    assert (bundle / "Update From Older Version.bat").is_file()

    # Create a realistic older portable folder with DB, settings, cached icon, and a secret file that must NOT copy
    old_root = tmp_path / "old-portable"
    old_data = old_root / "data"
    old_data.mkdir(parents=True)
    conn = open_database(old_data / "tracker.db")
    try:
        add_game(conn, "Migrated Classic", clock=_fixed_clock)
    finally:
        conn.close()
    save_user_settings(old_data, {"profile_name": "Veteran", "sound_pack": "playstation"})
    icon_file = old_data / "cache" / "icons" / "games" / "0123456789abcdef01234567.png"
    icon_file.parent.mkdir(parents=True)
    icon_file.write_bytes(_TINY_PNG)
    (old_data / "secrets.txt").write_text("NEVER_COPY", encoding="utf-8")

    new_data = bundle / "data"
    res = import_portable_data(old_root, new_data)
    assert res.schema_version == 22
    assert res.configs_copied == 1
    assert res.icons_copied == 1
    assert not (new_data / "secrets.txt").exists()
    assert load_user_settings(new_data).profile_name == "Veteran"
    assert load_user_settings(new_data).sound_pack == "playstation"

    check_conn = open_database(new_data / "tracker.db")
    try:
        names = [r[0] for r in check_conn.execute("SELECT name FROM games")]
        assert "Migrated Classic" in names
    finally:
        check_conn.close()

    with pytest.raises(PortableBuildError):
        import_portable_data(new_data, new_data)
    with pytest.raises(PortableBuildError):
        import_portable_data(tmp_path / "empty_folder", new_data)


def test_server_endpoints_collections_friends_and_hero(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = _seed_game_with_achievements(conn, "Bloodborne", total=10, unlocked=7, steam_appid="999999")
    finally:
        conn.close()

    server = make_server(db_path, port=0)
    port = server.server_address[1]
    import threading

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        csrf = json.loads(urllib.request.urlopen(f"{base}/api/csrf").read())["csrf_token"]

        def _post(path: str, payload: dict) -> dict:
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read())

        # Create collection + assign game
        c_res = _post("/api/actions/create-collection", {"name": "Soulsborne", "color": "gold"})
        cid = c_res["collection"]["id"]
        _post("/api/actions/set-game-collections", {"game_id": gid, "collection_ids": [cid]})
        cols = json.loads(urllib.request.urlopen(f"{base}/api/collections").read())["collections"]
        assert len(cols) == 1 and cols[0]["game_ids"] == [gid]

        # Set & clear custom hero banner
        b64 = "data:image/png;base64," + base64.b64encode(_TINY_PNG).decode("ascii")
        h_res = _post("/api/actions/set-game-icon", {"game_id": gid, "target": "hero", "data_base64": b64})
        assert h_res["hero_icon"].startswith("/api/icons/games/")
        c_hero = _post("/api/actions/set-game-icon", {"game_id": gid, "clear_hero": True})
        assert c_hero["hero_icon"] is None

        # Export profile snapshot -> import as friend -> compare -> delete
        snap = json.loads(urllib.request.urlopen(f"{base}/api/profile-snapshot").read())
        snap["display_name"] = "Rival"
        imp = _post("/api/actions/import-friend", {"snapshot": snap})
        fid = imp["friend"]["id"]
        cmp = json.loads(urllib.request.urlopen(f"{base}/api/friends/{fid}/compare").read())
        assert cmp["mutual_summary"]["mutual_games_count"] == 1
        assert cmp["mutual_summary"]["tied"] == 1
        _post("/api/actions/delete-friend", {"friend_id": fid})
    finally:
        server.shutdown()
        server.server_close()


def test_live_presence_device_formatting_and_psn_parser(tmp_path: Path) -> None:
    from datetime import timedelta

    from achievement_tracker.adapters.psn import PsnHttpResponse, fetch_psn_live_presence
    from achievement_tracker.plugins import set_plugin_enabled
    from achievement_tracker.presence import (
        RemotePlayingEntry,
        load_live_presence,
        save_live_presence,
    )
    from achievement_tracker.timeutil import to_iso

    # 1. Fake PSN transport returning GTA VI on PS5
    class _FakePsnTransport:
        def request(self, method, url, *, headers=None, body=None, follow_redirects=True, timeout=15.0):
            payload = {
                "basicPresence": {
                    "availability": "availableToPlay",
                    "primaryPlatformInfo": {"onlineStatus": "online", "platform": "PS5"},
                    "gameTitleInfoList": [
                        {
                            "npTitleId": "PPSA99999_00",
                            "titleName": "GTA VI",
                            "format": "PS5",
                            "gameStatus": "Vice City",
                        }
                    ],
                }
            }
            return PsnHttpResponse(200, {}, json.dumps(payload).encode("utf-8"))

    set_plugin_enabled(tmp_path, "psn", True)
    pres, tok = fetch_psn_live_presence(
        npsso="x" * 64,
        access_token="cached_tok",
        transport=_FakePsnTransport(),
        data_dir=tmp_path,
    )
    assert tok == "cached_tok"
    assert pres.online is True
    assert pres.platform == "PS5"
    assert pres.title_name == "GTA VI"
    assert pres.game_status == "Vice City"

    # 2. Save live presence + local PC session -> build_summary formats "<Name> playing <Game> on <Device>"
    save_user_settings(tmp_path, {"profile_name": "Dolphiny"})
    conn = open_database(tmp_path / "tracker.db")
    try:
        gid_pc = add_game(conn, "VALORANT", clock=_fixed_clock)
        now_iso = to_iso(_fixed_clock())
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, last_seen_at, pid, process_create_time) VALUES (?, ?, ?, 1234, 1.0)",
            (gid_pc, now_iso, now_iso),
        )
        conn.commit()
        save_live_presence(
            tmp_path,
            [
                RemotePlayingEntry(
                    source="psn",
                    title="GTA VI",
                    device="PS5",
                    started_at=now_iso,
                    external_id="PPSA99999_00",
                    details="Vice City",
                )
            ],
            clock=_fixed_clock,
        )
        summary = build_summary(conn, clock=_fixed_clock)
        assert summary["profile_name"] == "Dolphiny"
        by_src = {p["source"]: p for p in summary["playing_now"]}
        assert by_src["pc"]["status_text"] == "Dolphiny playing VALORANT"
        assert by_src["pc"]["device"] == "PC"
        assert by_src["psn"]["status_text"] == "Dolphiny playing GTA VI on PS5"
        assert by_src["psn"]["device"] == "PS5"
        assert by_src["psn"]["game_id"] is None

        # Stale presence (>120s old) expires automatically
        later = _fixed_clock() + timedelta(seconds=180)
        assert load_live_presence(tmp_path, now=later) == []
    finally:
        conn.close()


def test_discord_rpc_framing_and_accent_settings(tmp_path: Path) -> None:
    from achievement_tracker.discord_rpc import (
        DiscordActivity,
        decode_ipc_header,
        encode_ipc_frame,
    )

    act_pc = DiscordActivity(game_name="Elden Ring", device="PC", unlocked=28, total=42, started_epoch=1700000000)
    p_pc = act_pc.to_payload()
    assert p_pc["details"] == "Playing Elden Ring"
    assert p_pc["state"] == "28/42 Achievements (67%)"
    assert p_pc["timestamps"]["start"] == 1700000000

    act_ps5 = DiscordActivity(game_name="GTA VI", device="PS5", extra_status="Vice City")
    p_ps5 = act_ps5.to_payload()
    assert p_ps5["details"] == "Playing GTA VI on PS5"
    assert p_ps5["state"] == "Vice City"

    frame = encode_ipc_frame(1, {"cmd": "SET_ACTIVITY"})
    op, length = decode_ipc_header(frame[:8])
    assert op == 1
    assert length == len(frame) - 8
    assert json.loads(frame[8:].decode("utf-8")) == {"cmd": "SET_ACTIVITY"}

    # Settings validation for accent_color + discord RPC
    s = save_user_settings(
        tmp_path,
        {"accent_color": "#0070D1", "discord_rpc_enabled": True, "discord_app_id": "123456789012345678"},
    )
    assert s.accent_color == "#0070d1"
    assert s.discord_rpc_enabled is True
    assert s.discord_app_id == "123456789012345678"
    with pytest.raises(ValueError):
        save_user_settings(tmp_path, {"accent_color": "blue"})
    with pytest.raises(ValueError):
        save_user_settings(tmp_path, {"discord_app_id": "not-digits"})


def test_minecraft_balatro_undertale_subnautica_save_parsers(tmp_path: Path, monkeypatch) -> None:
    import zlib

    from achievement_tracker.game_saves import (
        parse_balatro_saves,
        parse_minecraft_saves,
        parse_subnautica_saves,
        parse_undertale_saves,
    )

    # Minecraft Java JSON advancements + stats
    mc_world = tmp_path / "appdata" / ".minecraft" / "saves" / "SurvivalWorld"
    (mc_world / "advancements").mkdir(parents=True)
    (mc_world / "stats").mkdir(parents=True)
    (mc_world / "advancements" / "player-uuid.json").write_text(
        json.dumps(
            {
                "minecraft:story/mine_diamond": {"done": True, "criteria": {"diamond": "2026-05-01 10:00:00 +0000"}},
                "minecraft:end/kill_dragon": {"done": True, "criteria": {"killed_dragon": "2026-05-02 10:00:00 +0000"}},
                "minecraft:recipes/misc/charcoal": {"done": True},
            }
        ),
        encoding="utf-8",
    )
    (mc_world / "stats" / "player-uuid.json").write_text(
        json.dumps({"stats": {"minecraft:custom": {"minecraft:play_time": 72000}}}),
        encoding="utf-8",
    )
    mc_items, mc_secs = parse_minecraft_saves([mc_world / "advancements" / "player-uuid.json"])
    assert {i.title for i in mc_items} == {"Diamonds!", "Free the End"}
    assert mc_secs == pytest.approx(3600.0)

    # Balatro raw-DEFLATE Lua table
    bal_dir = tmp_path / "appdata" / "Balatro" / "1"
    bal_dir.mkdir(parents=True)
    lua_txt = (
        'return {["career_stats"]={["c_wins"]=2,["c_cards_played"]=3000},'
        '["high_scores"]={["hand"]={["amt"]=1500000},["furthest_ante"]={["amt"]=9}}}'
    )
    comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    (bal_dir / "profile.jkr").write_bytes(comp.compress(lua_txt.encode("utf-8")) + comp.flush())
    bal_items, _ = parse_balatro_saves([bal_dir / "profile.jkr"])
    bal_done = {i.key for i in bal_items if i.achieved}
    assert {"ante_up", "ante_upper", "heads_up", "card_player", "10k", "1000k"} <= bal_done

    # Undertale plain INI
    ut_dir = tmp_path / "localappdata" / "UNDERTALE"
    ut_dir.mkdir(parents=True)
    (ut_dir / "undertale.ini").write_text(
        "[General]\nWon=1.000000\nBC=1.000000\nRoom=190.000000\nTime=54000.000000\n",
        encoding="utf-8",
    )
    ut_items, ut_secs = parse_undertale_saves([ut_dir / "undertale.ini"])
    assert {"ut_neutral", "ut_pacifist"} <= {i.key for i in ut_items if i.achieved}
    assert ut_secs == pytest.approx(1800.0)

    # Subnautica plain JSON
    sub_dir = tmp_path / "sub_install" / "SNAppData" / "SavedGames" / "slot0000"
    sub_dir.mkdir(parents=True)
    (sub_dir / "gameinfo.json").write_text(
        json.dumps({"gameTime": 4200.0, "storyGoals": ["Goal_Seamoth", "AuroraRadiationFixed"]}),
        encoding="utf-8",
    )
    sub_items, sub_secs = parse_subnautica_saves([sub_dir / "gameinfo.json"])
    assert {"sub_feet_wet", "sub_seamoth", "sub_aurora"} <= {i.key for i in sub_items if i.achieved}
    assert sub_secs == pytest.approx(4200.0)

    # End-to-end sync_known_game_saves
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    conn = open_database(tmp_path / "tracker.db")
    try:
        add_game(conn, "Minecraft", clock=_fixed_clock)
        g_bal = add_game(conn, "Balatro", clock=_fixed_clock)
        set_external_id(conn, g_bal, "steam", "2379780", clock=_fixed_clock)
        g_ut = add_game(conn, "Undertale", clock=_fixed_clock)
        set_external_id(conn, g_ut, "steam", "391540", clock=_fixed_clock)
        g_sub = add_game(conn, "Subnautica", clock=_fixed_clock)
        set_external_id(conn, g_sub, "steam", "264710", clock=_fixed_clock)
        add_executable(conn, g_sub, install_dir=str(tmp_path / "sub_install"), clock=_fixed_clock)

        results = sync_known_game_saves(conn, clock=_fixed_clock)
        assert {r.game_key for r in results} == {"minecraft", "balatro", "undertale", "subnautica"}
        assert all(r.newly_unlocked >= 2 for r in results)
    finally:
        conn.close()


def test_trophy_hunter_planner_and_analytics(tmp_path: Path) -> None:
    from achievement_tracker.server import build_achievements

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = _seed_game_with_achievements(conn, "Sekiro", total=6, unlocked=2, steam_appid="814380")
        # Flag one locked achievement as missable
        locked_rows = conn.execute(
            """
            SELECT a.id FROM achievements a
            LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
            WHERE a.game_id = ? AND u.achievement_id IS NULL
            ORDER BY a.id
            """,
            (gid,),
        ).fetchall()
        miss_aid = int(locked_rows[0]["id"])
        conn.execute("UPDATE achievements SET missable = 1 WHERE id = ?", (miss_aid,))
        conn.commit()
    finally:
        conn.close()

    server = make_server(db_path, port=0)
    port = server.server_address[1]
    import threading

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        csrf = json.loads(urllib.request.urlopen(f"{base}/api/csrf").read())["csrf_token"]
        req = urllib.request.Request(
            f"{base}/api/actions/toggle-hunting",
            data=json.dumps({"achievement_id": miss_aid, "hunting": True}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            method="POST",
        )
        res = json.loads(urllib.request.urlopen(req).read())
        assert res["hunting"] is True
    finally:
        server.shutdown()
        server.server_close()

    conn = open_database(db_path)
    try:
        ach_view = build_achievements(conn, game_id=gid)
        hs = ach_view["hunter_summary"]
        assert hs is not None
        assert len(hs["missable_locked"]) == 1
        assert hs["missable_locked"][0]["achievement_id"] == miss_aid
        assert len(hs["hunting_locked"]) == 1
        assert len(hs["suggested_next"]) >= 1

        summary = build_summary(conn, clock=_fixed_clock)
        assert len(summary["hunting_targets"]) == 1
        assert summary["hunting_targets"][0]["achievement_id"] == miss_aid
        an = summary["analytics"]
        assert len(an["monthly_unlocks"]) == 12
        assert an["started_games"] == 1
        assert an["avg_completion_percent"] == pytest.approx(33.3, abs=0.2)
        assert an["longest_streak_days"] >= 1
    finally:
        conn.close()


def test_custom_wav_timeline_ra_sync_and_launch_mode(tmp_path: Path) -> None:
    from achievement_tracker.adapters import HttpResponse
    from achievement_tracker.adapters.retroachievements import sync_retroachievements_account
    from achievement_tracker.notifications import (
        clear_custom_sound,
        custom_sound_status,
        save_custom_sound,
        scale_wav_volume,
    )
    from achievement_tracker.plugins import set_plugin_enabled

    # 1. launch_mode validation
    s = save_user_settings(tmp_path, {"launch_mode": "browser", "ra_username": "RetroPlayer"})
    assert s.launch_mode == "browser"
    assert s.ra_username == "RetroPlayer"
    with pytest.raises(ValueError):
        save_user_settings(tmp_path, {"launch_mode": "invalid"})

    # 2. Custom WAV validation, scaling & HTTP upload/download/clear
    valid_wav = synthesize_trophy_chime_wav("gold", pack="classic", volume=100)
    saved_path = save_custom_sound(tmp_path, "unlock", valid_wav)
    assert saved_path.is_file()
    assert custom_sound_status(tmp_path) == {"unlock": True, "platinum": False}
    scaled = scale_wav_volume(valid_wav, 25)
    assert scaled.startswith(b"RIFF") and len(scaled) == len(valid_wav)
    with pytest.raises(ValueError):
        save_custom_sound(tmp_path, "unlock", b"not a wav file")
    assert clear_custom_sound(tmp_path, "unlock") is True

    # 3. RetroAchievements 1-click account sync
    set_plugin_enabled(tmp_path, "retroachievements", True)

    class _FakeRaFetcher:
        def get(self, url: str, *, headers=None, timeout: float = 15.0):
            if "API_GetUserRecentlyPlayedGames" in url:
                body = json.dumps([{"GameID": 1001, "Title": "Chrono Trigger", "ConsoleName": "SNES"}])
                return HttpResponse(200, body.encode("utf-8"))
            body = json.dumps(
                {
                    "Achievements": {
                        "1": {
                            "ID": 1,
                            "Title": "Millennial Fair",
                            "Description": "Visit the fair",
                            "DateEarnedHardcore": "2026-06-01 10:00:00",
                            "Points": 10,
                            "BadgeName": "12345",
                        }
                    }
                }
            )
            return HttpResponse(200, body.encode("utf-8"))

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        ra_res = sync_retroachievements_account(
            conn,
            api_key="test_ra_key",
            username="RetroPlayer",
            data_dir=tmp_path,
            fetcher=_FakeRaFetcher(),
            clock=_fixed_clock,
        )
        assert ra_res.games_synced == 1
        assert ra_res.games_created == 1
        assert ra_res.newly_unlocked == 1
    finally:
        conn.close()

    # 4. HTTP Timeline + Custom Sound upload/serve/clear endpoints
    server = make_server(db_path, port=0)
    port = server.server_address[1]
    import threading

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        csrf = json.loads(urllib.request.urlopen(f"{base}/api/csrf").read())["csrf_token"]

        tl = json.loads(urllib.request.urlopen(f"{base}/api/timeline").read())
        assert tl["total"] == 1
        assert tl["items"][0]["title"] == "Millennial Fair"
        assert tl["items"][0]["month_key"] == "2026-06"

        b64_wav = "data:audio/wav;base64," + base64.b64encode(valid_wav).decode("ascii")
        req = urllib.request.Request(
            f"{base}/api/actions/set-custom-sound",
            data=json.dumps({"slot": "platinum", "data_base64": b64_wav}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            method="POST",
        )
        up = json.loads(urllib.request.urlopen(req).read())
        assert up["status"]["platinum"] is True
        dl_wav = urllib.request.urlopen(f"{base}/api/custom-sound/platinum").read()
        assert dl_wav == valid_wav
    finally:
        server.shutdown()
        server.server_close()



