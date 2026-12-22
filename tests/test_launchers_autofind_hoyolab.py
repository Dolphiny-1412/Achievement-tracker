from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from achievement_tracker.adapters import AdapterError, HttpResponse
from achievement_tracker.adapters.hoyolab import load_hoyolab_zzz_state, sync_hoyolab_zzz_summary
from achievement_tracker.db import open_database
from achievement_tracker.discovery import scan_battlenet, scan_gog, scan_riot, scan_ubisoft
from achievement_tracker.plugins import PluginDisabledError, set_plugin_enabled
from achievement_tracker.registry import add_executable, add_game, set_external_id
from achievement_tracker.server import make_server
from achievement_tracker.watchers import auto_discover_appid_directories, find_achievement_files_for_game


def test_auto_discover_appid_directories_and_find_game_file(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Cuphead")
        set_external_id(conn, gid, "steam", "268910")
        gid2 = add_game(conn, "Signalis")
        set_external_id(conn, gid2, "steam", "1262350")

        # Simulate nested generic user-data root with numeric AppID subfolders
        fake_root = tmp_path / "appdata"
        p1 = fake_root / "VendorA" / "Saves" / "268910"
        p1.mkdir(parents=True)
        (p1 / "achievements.ini").write_text("[Achievements]\nDefeatBoss=1\n", encoding="utf-8")

        p2 = fake_root / "VendorA" / "Saves" / "1262350" / "Stats"
        p2.mkdir(parents=True)
        (p2 / "achievements.json").write_text('{"A": {"earned": true}}', encoding="utf-8")

        # Unrelated folder with non-library AppID should be ignored
        p_other = fake_root / "Other" / "9999999"
        p_other.mkdir(parents=True)
        (p_other / "achievements.json").write_text("{}", encoding="utf-8")

        found = auto_discover_appid_directories(conn, search_roots=[fake_root])
        assert len(found) == 1
        assert found[0][0] == (fake_root / "VendorA" / "Saves").resolve()
        assert found[0][1] == 2

        # Per-game auto-search finds both install_dir and AppID match
        game_dir = tmp_path / "CupheadInstall"
        game_dir.mkdir()
        (game_dir / "achievements.txt").write_text("DefeatBoss\n", encoding="utf-8")
        add_executable(conn, gid, install_dir=str(game_dir))

        hits = find_achievement_files_for_game(conn, gid, search_roots=[fake_root])
        assert len(hits) == 2
        assert {fmt for _, fmt in hits} == {"txt_lines", "ini_map"}
    finally:
        conn.close()


def test_ubisoft_battlenet_gog_and_riot_scanners(tmp_path: Path) -> None:
    # Ubisoft folder
    ubi_root = tmp_path / "Ubisoft Games"
    (ubi_root / "Assassin's Creed Mirage").mkdir(parents=True)
    (ubi_root / "Assassin's Creed Mirage" / "ACMirage.exe").write_bytes(b"MZ")
    u_res = scan_ubisoft(roots=[ubi_root], include_registry=False, pe_reader=lambda _p: {})
    assert [g.title for g in u_res.games] == ["Assassin's Creed Mirage"]
    assert u_res.games[0].launcher == "Ubisoft"

    # Battle.net folder (skips Battle.net client subfolder)
    bn_root = tmp_path / "Battle.net"
    (bn_root / "Diablo IV").mkdir(parents=True)
    (bn_root / "Diablo IV" / "Diablo IV.exe").write_bytes(b"MZ")
    (bn_root / "Battle.net.18107").mkdir(parents=True)
    (bn_root / "Battle.net.18107" / "Battle.net.exe").write_bytes(b"MZ")
    b_res = scan_battlenet(roots=[bn_root], include_registry=False, pe_reader=lambda _p: {})
    assert [g.title for g in b_res.games] == ["Diablo IV"]
    assert b_res.games[0].launcher == "Battle.net"

    # GOG folder
    gog_root = tmp_path / "GOG Galaxy"
    (gog_root / "Dungeon Keeper 2").mkdir(parents=True)
    (gog_root / "Dungeon Keeper 2" / "DKII.exe").write_bytes(b"MZ")
    g_res = scan_gog(roots=[gog_root], include_registry=False, pe_reader=lambda _p: {})
    assert [g.title for g in g_res.games] == ["Dungeon Keeper 2"]
    assert g_res.games[0].launcher == "GOG"

    # Riot installs JSON
    val_dir = tmp_path / "Riot Games" / "VALORANT" / "live"
    val_dir.mkdir(parents=True)
    (val_dir / "VALORANT.exe").write_bytes(b"MZ")
    rc_json = tmp_path / "RiotClientInstalls.json"
    rc_json.write_text(
        json.dumps({"associated_client": {str(val_dir): str(tmp_path / "RiotClientServices.exe")}}),
        encoding="utf-8",
    )
    r_res = scan_riot(installs_json=rc_json, include_registry=False, pe_reader=lambda _p: {})
    assert [g.title for g in r_res.games] == ["VALORANT"]
    assert r_res.games[0].launcher == "Riot"


def test_hoyolab_zzz_summary_disabled_by_default_and_sync(tmp_path: Path) -> None:
    # Disabled by default!
    with pytest.raises(PluginDisabledError):
        sync_hoyolab_zzz_summary(data_dir=tmp_path, ltuid="12345", ltoken="secret_tok")

    set_plugin_enabled(tmp_path, "hoyolab", True)

    class FakeHoyoFetcher:
        def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
            if "getGameRecordCard" in url:
                return HttpResponse(
                    200,
                    json.dumps(
                        {
                            "retcode": 0,
                            "data": {
                                "list": [
                                    {
                                        "game_id": 8,
                                        "game_name": "Zenless Zone Zero",
                                        "game_role_id": "1500123456",
                                        "region": "prod_gf_eu",
                                        "nickname": "ProxyOne",
                                        "level": 58,
                                    }
                                ]
                            },
                        }
                    ).encode("utf-8"),
                )
            if "/zzz/index" in url:
                return HttpResponse(
                    200,
                    json.dumps(
                        {
                            "retcode": 0,
                            "data": {
                                "stats": {
                                    "achievement_count": 412,
                                    "active_days": 210,
                                    "avatar_num": 28,
                                    "buddy_num": 19,
                                    "world_level_name": "Legendary Proxy",
                                }
                            },
                        }
                    ).encode("utf-8"),
                )
            return HttpResponse(404, b"{}")

    res = sync_hoyolab_zzz_summary(
        data_dir=tmp_path,
        ltuid="12345",
        ltoken="secret_tok",
        fetcher=FakeHoyoFetcher(),
    )
    assert res.uid == "1500123456"
    assert res.nickname == "ProxyOne"
    assert res.inter_knot_level == 58
    assert res.achievement_count == 412
    assert res.agents_count == 28
    assert res.bangboos_count == 19

    # Cached state never stores secret cookies
    raw_file = (tmp_path / "hoyolab_zzz.json").read_text(encoding="utf-8")
    assert "secret_tok" not in raw_file
    st = load_hoyolab_zzz_state(tmp_path)
    assert st["achievement_count"] == 412

    # Verify /api/hoyolab-zzz-status + /api/actions/browse-achievement-file
    db_path = tmp_path / "tracker.db"
    open_database(db_path).close()
    srv = make_server(db_path, port=0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        host = f"127.0.0.1:{port}"
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/hoyolab-zzz-status", headers={"Host": host})
        hdoc = json.loads(c.getresponse().read())
        assert hdoc["enabled"] is True
        assert hdoc["achievement_count"] == 412
        assert "ltoken" not in json.dumps(hdoc)

        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]
        body = json.dumps({"title": "Pick test"}).encode("utf-8")
        c.request(
            "POST",
            "/api/actions/browse-achievement-file",
            body=body,
            headers={
                "Host": host,
                "Origin": f"http://{host}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(body)),
            },
        )
        r = c.getresponse()
        assert r.status == 200
        bdoc = json.loads(r.read())
        assert bdoc["ok"] is True and bdoc["file_path"] is None
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_monthly_and_yearly_recap_and_gdiplus_missing_icon(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from achievement_tracker.notifications import _draw_gdiplus_image
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.server import build_summary
    from achievement_tracker.unlocks import manual_toggle_achievement_unlock, record_imported_achievements

    assert _draw_gdiplus_image(0, tmp_path / "missing.png", 0, 0, 48, 48) is False

    db_path = tmp_path / "recap.db"
    conn = open_database(db_path)
    try:
        g1 = add_game(conn, "Bloodborne")
        g2 = add_game(conn, "Hollow Knight")

        # Bloodborne: June 2026 gold (4.5%), Feb 2026 platinum (2.1%), Nov 2025 bronze (50%)
        record_imported_achievements(
            conn,
            game_id=g1,
            items=[
                ImportedAchievement(
                    key="bb_gold",
                    title="Yharnam Queen",
                    description="Defeat Yharnam",
                    achieved=True,
                    unlocked_at=datetime(2026, 6, 10, 18, 0, tzinfo=timezone.utc),
                    platform="psn",
                    grade="gold",
                    rarity_percent=4.5,
                ),
                ImportedAchievement(
                    key="bb_plat",
                    title="Bloodborne",
                    description="All trophies acquired",
                    achieved=True,
                    unlocked_at=datetime(2026, 2, 14, 20, 0, tzinfo=timezone.utc),
                    platform="psn",
                    grade="platinum",
                    rarity_percent=2.1,
                ),
                ImportedAchievement(
                    key="bb_old",
                    title="Old Trophy",
                    description="From 2025",
                    achieved=True,
                    unlocked_at=datetime(2025, 11, 1, 10, 0, tzinfo=timezone.utc),
                    platform="psn",
                    grade="bronze",
                    rarity_percent=50.0,
                ),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        # Hollow Knight: locked rare platinum self-reported in June 2026 -> 0 XP, 0 platinums, ignored for rarest!
        record_imported_achievements(
            conn,
            game_id=g2,
            items=[
                ImportedAchievement(
                    key="hk_self",
                    title="Steel Heart",
                    description="Self ticked",
                    achieved=False,
                    platform="psn",
                    grade="platinum",
                    rarity_percent=0.5,
                ),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        hk_aid = int(conn.execute("SELECT id FROM achievements WHERE key = 'hk_self'").fetchone()[0])
        manual_toggle_achievement_unlock(
            conn,
            hk_aid,
            unlocked=True,
            clock=lambda: datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc),
        )

        # Sessions: 2h in June 2026, 3h in Feb 2026, 5h in Nov 2025
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, ended_at, last_seen_at, end_reason) VALUES (?, ?, ?, ?, 'process_exit')",
            (g1, "2026-06-10T16:00:00.000Z", "2026-06-10T18:00:00.000Z", "2026-06-10T18:00:00.000Z"),
        )
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, ended_at, last_seen_at, end_reason) VALUES (?, ?, ?, ?, 'process_exit')",
            (g1, "2026-02-14T17:00:00.000Z", "2026-02-14T20:00:00.000Z", "2026-02-14T20:00:00.000Z"),
        )
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, ended_at, last_seen_at, end_reason) VALUES (?, ?, ?, ?, 'process_exit')",
            (g2, "2025-11-01T10:00:00.000Z", "2025-11-01T15:00:00.000Z", "2025-11-01T15:00:00.000Z"),
        )
        conn.commit()

        fixed_now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        summary = build_summary(conn, clock=lambda: fixed_now)
        recap = summary["recap"]

        month = recap["month"]
        assert month["label"] == "June 2026"
        assert month["unlocks_count"] == 2  # 1 verified + 1 self-reported in June
        assert month["platinums"] == 0  # self-reported platinum must NOT count!
        assert month["xp_earned"] > 0
        assert month["sessions_count"] == 1
        assert month["playtime_seconds"] == 7200.0
        assert month["rarest_unlock"]["title"] == "Yharnam Queen"  # self-reported 0.5% ignored!
        assert month["top_games"][0]["name"] == "Bloodborne"

        year = recap["year"]
        assert year["label"] == "2026"
        assert year["unlocks_count"] == 3  # June (2) + Feb (1), excludes 2025
        assert year["platinums"] == 1
        assert year["xp_earned"] > month["xp_earned"]
        assert year["sessions_count"] == 2
        assert year["playtime_seconds"] == 18000.0
        assert year["rarest_unlock"]["title"] == "Bloodborne"
        assert year["rarest_unlock"]["rarity_percent"] == 2.1
    finally:
        conn.close()


def test_hide_and_unhide_game_excludes_from_profile_achievements_and_restores(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.processes import ProcessInfo
    from achievement_tracker.registry import load_matcher
    from achievement_tracker.server import (
        build_achievements,
        build_sessions,
        build_summary,
        build_v1_events,
        build_v1_games,
    )
    from achievement_tracker.unlocks import record_imported_achievements

    db_path = tmp_path / "hide_test.db"
    conn = open_database(db_path)
    try:
        pr = add_game(conn, "THE PLAYROOM")
        bb = add_game(conn, "Bloodborne")
        add_executable(conn, pr, process_name="playroom.exe")
        add_executable(conn, bb, process_name="bloodborne.exe")

        fixed_now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
        for gid, key, title, grade, rarity in [
            (pr, "pr_1", "AR Bots", "gold", 8.0),
            (bb, "bb_1", "Father Gascoigne", "bronze", 45.0),
        ]:
            record_imported_achievements(
                conn,
                game_id=gid,
                items=[
                    ImportedAchievement(
                        key=key,
                        title=title,
                        description=f"Desc for {title}",
                        achieved=True,
                        unlocked_at=datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc),
                        platform="psn",
                        grade=grade,
                        rarity_percent=rarity,
                    )
                ],
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="psn",
                clock=lambda: fixed_now,
            )
            conn.execute(
                "INSERT INTO sessions (game_id, started_at, ended_at, last_seen_at, end_reason) "
                "VALUES (?, '2026-06-10T10:00:00.000Z', '2026-06-10T11:00:00.000Z', '2026-06-10T11:00:00.000Z', 'process_exit')",
                (gid,),
            )
        conn.commit()
    finally:
        conn.close()

    srv = make_server(db_path, port=0, clock=lambda: fixed_now)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        host = f"127.0.0.1:{port}"
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        def _post_hide(gid: int, hidden: bool) -> dict:
            body = json.dumps({"game_id": gid, "hidden": hidden}).encode("utf-8")
            c.request(
                "POST",
                "/api/actions/set-game-hidden",
                body=body,
                headers={
                    "Host": host,
                    "Origin": f"http://{host}",
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf,
                    "Content-Length": str(len(body)),
                },
            )
            r = c.getresponse()
            assert r.status == 200
            return json.loads(r.read())

        # 1. Hide THE PLAYROOM via HTTP action
        res_hide = _post_hide(pr, True)
        assert res_hide["ok"] is True and res_hide["hidden"] is True

        conn2 = open_database(db_path)
        try:
            s = build_summary(conn2, clock=lambda: fixed_now)
            assert s["game_count"] == 1
            assert s["hidden_count"] == 1
            assert s["total_unlocks"] == 1
            assert s["total_definitions"] == 1
            assert s["total_playtime_seconds"] == 3600.0
            assert s["trophy_grades"]["gold"] == 0
            assert s["trophy_grades"]["bronze"] == 1
            assert s["profile_score"]["total_unlocks"] == 1
            assert [u["title"] for u in s["recent_unlocks"]] == ["Father Gascoigne"]
            assert [u["title"] for u in s["rarest_unlocks"]] == ["Father Gascoigne"]
            assert s["recap"]["month"]["unlocks_count"] == 1
            assert s["recap"]["month"]["playtime_seconds"] == 3600.0

            # Hidden game excluded from global Achievements, sessions, v1 games, v1 events, and matcher
            all_ach = build_achievements(conn2)
            assert [a["title"] for a in all_ach["catalog"]] == ["Father Gascoigne"]
            # Still inspectable when explicitly opened by game_id (so user can inspect before unhiding)
            pr_ach = build_achievements(conn2, game_id=pr)
            assert [a["title"] for a in pr_ach["catalog"]] == ["AR Bots"]

            sess = build_sessions(conn2, days=30, limit=50, clock=lambda: fixed_now)
            assert [x["name"] for x in sess["sessions"]] == ["Bloodborne"]
            v1g = build_v1_games(conn2, clock=lambda: fixed_now)
            assert [g["name"] for g in v1g["games"]] == ["Bloodborne"]
            v1e = build_v1_events(conn2, clock=lambda: fixed_now)
            assert [e["title"] for e in v1e["events"]] == ["Father Gascoigne"]

            m = load_matcher(conn2)
            assert m.match(ProcessInfo(1, "playroom.exe", None, 1.0)) == set()
            assert m.match(ProcessInfo(2, "bloodborne.exe", None, 1.0)) == {bb}
        finally:
            conn2.close()

        # 2. Unhide THE PLAYROOM -> everything reappears with zero data loss!
        res_unhide = _post_hide(pr, False)
        assert res_unhide["ok"] is True and res_unhide["hidden"] is False

        conn3 = open_database(db_path)
        try:
            s2 = build_summary(conn3, clock=lambda: fixed_now)
            assert s2["game_count"] == 2
            assert s2["hidden_count"] == 0
            assert s2["total_unlocks"] == 2
            assert s2["total_playtime_seconds"] == 7200.0
            assert s2["trophy_grades"]["gold"] == 1
            assert s2["profile_score"]["total_unlocks"] == 2
            assert len(build_achievements(conn3)["catalog"]) == 2
            assert load_matcher(conn3).match(ProcessInfo(1, "playroom.exe", None, 1.0)) == {pr}
        finally:
            conn3.close()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_guided_connected_accounts_save_and_disconnect_secrets_never_leak(tmp_path: Path) -> None:
    from achievement_tracker.credentials import MemoryCredentialStore

    db_path = tmp_path / "acct_test.db"
    open_database(db_path).close()
    mem_store = MemoryCredentialStore()

    srv = make_server(db_path, port=0, credential_store=mem_store)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        host = f"127.0.0.1:{port}"
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        def _post(path: str, payload: dict) -> tuple[int, dict]:
            body = json.dumps(payload).encode("utf-8")
            c.request(
                "POST",
                path,
                body=body,
                headers={
                    "Host": host,
                    "Origin": f"http://{host}",
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf,
                    "Content-Length": str(len(body)),
                },
            )
            r = c.getresponse()
            return r.status, json.loads(r.read())

        # Save both HoYoLAB secrets in one click + auto-enable plugin + store public display label
        st, doc = _post(
            "/api/actions/save-account-secret",
            {
                "plugin_id": "hoyolab",
                "secrets": {"hoyolab_ltuid": "998877", "hoyolab_ltoken": "v2_super_secret_val"},
                "account_label": "ProxyPlayer",
                "enable_plugin": True,
            },
        )
        assert st == 200
        assert doc["ok"] is True
        assert doc["enabled"] is True
        assert doc["secret_configured"] is True
        assert doc["account_label"] == "ProxyPlayer"
        assert "v2_super_secret_val" not in json.dumps(doc)
        assert mem_store.get("hoyolab_ltuid") == "998877"
        assert mem_store.get("hoyolab_ltoken") == "v2_super_secret_val"

        # /api/plugins-status reflects Connected + account_label without leaking any secret
        c.request("GET", "/api/plugins-status", headers={"Host": host})
        pdoc = json.loads(c.getresponse().read())
        assert "v2_super_secret_val" not in json.dumps(pdoc)
        hoyo = next(p for p in pdoc["plugins"] if p["id"] == "hoyolab")
        assert hoyo["enabled"] is True and hoyo["secret_configured"] is True
        assert hoyo["account_label"] == "ProxyPlayer"

        # Unknown secret rejected
        st_bad, _ = _post(
            "/api/actions/save-account-secret",
            {"plugin_id": "hoyolab", "secrets": {"psn_npsso": "wrong_plugin_secret"}},
        )
        assert st_bad == 400

        # Disconnect deletes secrets and disables plugin
        st_del, ddoc = _post("/api/actions/delete-account-secret", {"plugin_id": "hoyolab"})
        assert st_del == 200
        assert ddoc["enabled"] is False and ddoc["secret_configured"] is False
        assert mem_store.get("hoyolab_ltuid") is None
        assert mem_store.get("hoyolab_ltoken") is None

        # Sync-all, browse-folder, and browser-signin all return clean HTTP 200 on a fresh DB
        st_sa, sadoc = _post("/api/actions/sync-all", {})
        assert st_sa == 200 and sadoc["ok"] is True
        st_bf, bfdoc = _post("/api/actions/browse-folder", {"title": "Pick folder"})
        assert st_bf == 200 and bfdoc["ok"] is True and bfdoc["folder_path"] is None
        st_bs, bsdoc = _post("/api/actions/browser-signin", {"provider": "psn"})
        assert st_bs == 200 and bsdoc["ok"] is True and bsdoc["cancelled"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_auto_find_works_on_blank_db_and_common_game_folders(tmp_path: Path) -> None:
    from achievement_tracker.discovery import scan_common_game_folders

    # Blank DB (0 games linked) still discovers structural <appid>/achievements.json when include_unlinked=True
    db_path = tmp_path / "blank.db"
    conn = open_database(db_path)
    try:
        root = tmp_path / "public_docs"
        p = root / "Saves" / "1245620"
        p.mkdir(parents=True)
        (p / "achievements.json").write_text('{"ACH_1": {"earned": true}}', encoding="utf-8")
        found = auto_discover_appid_directories(conn, search_roots=[root], include_unlinked=True)
        assert len(found) == 1
        assert found[0][0] == (root / "Saves").resolve()
        assert found[0][1] == 1
    finally:
        conn.close()

    # scan_common_game_folders discovers games inside a standard Games directory safely
    groot = tmp_path / "Games"
    (groot / "Hollow Knight").mkdir(parents=True)
    (groot / "Hollow Knight" / "hollow_knight.exe").write_bytes(b"MZ")
    res = scan_common_game_folders(roots=[groot], pe_reader=lambda _p: {})
    assert [g.title for g in res.games] == ["Hollow Knight"]

    # scan_folder also handles picking a single game folder directly (e.g. D:\Games\Elden Ring)
    from achievement_tracker.discovery import scan_folder

    single = tmp_path / "Elden Ring"
    single.mkdir()
    (single / "eldenring.exe").write_bytes(b"MZ")
    (single / "Data").mkdir()
    res_single = scan_folder(single, pe_reader=lambda _p: {})
    assert [g.title for g in res_single.games] == ["ELDEN RING"]


def test_sync_game_endpoint_returns_clean_summary(tmp_path: Path) -> None:
    db_path = tmp_path / "sync_game.db"
    game_dir = tmp_path / "Cuphead"
    game_dir.mkdir()
    (game_dir / "achievements.json").write_text(
        json.dumps({"BOSS_1": {"earned": True, "earned_time": 1700000000}}),
        encoding="utf-8",
    )
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Cuphead")
        add_executable(conn, gid, install_dir=str(game_dir))
    finally:
        conn.close()

    srv = make_server(db_path, port=0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        host = f"127.0.0.1:{srv.server_address[1]}"
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request("GET", "/api/csrf", headers={"Host": host})
        tok = json.loads(c.getresponse().read())["csrf_token"]

        body = json.dumps({"game_id": gid}).encode()
        c.request(
            "POST",
            "/api/actions/sync-game",
            body=body,
            headers={
                "Host": host,
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                "X-CSRF-Token": tok,
            },
        )
        r = c.getresponse()
        doc = json.loads(r.read())
        assert r.status == 200, doc
        assert doc["ok"] is True
        assert doc["game_id"] == gid
        assert doc["game_name"] == "Cuphead"
        assert doc["save_files_synced"] == 1
        assert doc["newly_unlocked"] == 1
        assert "game_icon_updated" in doc
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_unlink_wrong_store_match_clears_data_and_prevents_rematch(tmp_path: Path) -> None:
    from achievement_tracker.adapters.steam import SteamStoreMatch, auto_enrich_game_catalogs
    from achievement_tracker.plugins import ImportedAchievement, set_plugin_enabled
    from achievement_tracker.registry import list_external_ids, set_external_id
    from achievement_tracker.unlocks import record_imported_achievements

    db_path = tmp_path / "unlink_test.db"
    set_plugin_enabled(tmp_path, "steam", True)
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Another Chance")
        set_external_id(conn, gid, "steam", "999999")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("wrong_1", "Wrong Steam Ach", "Wrong game", False, platform="steam"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        # Keep a real PC session to verify playtime is preserved
        conn.execute(
            "INSERT INTO sessions (game_id, started_at, ended_at, last_seen_at, end_reason) "
            "VALUES (?, '2026-06-10T10:00:00.000Z', '2026-06-10T11:00:00.000Z', '2026-06-10T11:00:00.000Z', 'process_exit')",
            (gid,),
        )
        conn.commit()
    finally:
        conn.close()

    srv = make_server(db_path, port=0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        host = f"127.0.0.1:{srv.server_address[1]}"
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request("GET", "/api/csrf", headers={"Host": host})
        tok = json.loads(c.getresponse().read())["csrf_token"]

        body = json.dumps({"game_id": gid}).encode()
        c.request(
            "POST",
            "/api/actions/unlink-platform-match",
            body=body,
            headers={
                "Host": host,
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                "X-CSRF-Token": tok,
            },
        )
        r = c.getresponse()
        doc = json.loads(r.read())
        assert r.status == 200, doc
        assert doc["external_ids_removed"] == 1
        assert doc["achievements_removed"] == 1
        assert doc["disable_auto_match"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)

    # Verify DB state: store link & wrong achievements gone, PC session preserved, auto-match stays blocked!
    conn = open_database(db_path)
    try:
        assert list_external_ids(conn, game_id=gid) == []
        assert conn.execute("SELECT count(*) FROM achievements WHERE game_id = ?", (gid,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sessions WHERE game_id = ?", (gid,)).fetchone()[0] == 1
        assert conn.execute("SELECT disable_auto_match FROM games WHERE id = ?", (gid,)).fetchone()[0] == 1

        called = []

        def fake_search(title, *, data_dir):
            called.append(title)
            return SteamStoreMatch(app_id="999999", name="Another Chance")

        enrich = auto_enrich_game_catalogs(conn, [gid], data_dir=tmp_path, search_fn=fake_search)
        assert enrich.matched_appids == 0
        assert called == []
        assert list_external_ids(conn, game_id=gid) == []
    finally:
        conn.close()


def test_nested_local_appid_detection_and_offline_save_sync(tmp_path: Path) -> None:
    from achievement_tracker.discovery import _read_local_steam_appid
    from achievement_tracker.watchers import sync_appid_directory

    # 1. Nested steam_appid.txt (e.g. Game/steam_appid.txt) detected offline
    g1_dir = tmp_path / "Elden Ring"
    (g1_dir / "Game").mkdir(parents=True)
    (g1_dir / "Game" / "steam_appid.txt").write_text("1245620\n", encoding="utf-8")
    assert _read_local_steam_appid(g1_dir) == "1245620"

    # 2. Small .ini AppId= and RealAppId= (preferring RealAppId over Spacewar 480) + Unity *_Data/Plugins
    g2_dir = tmp_path / "Split Fiction"
    (g2_dir / "Binaries" / "Win64").mkdir(parents=True)
    (g2_dir / "Binaries" / "Win64" / "config.ini").write_text(
        "[Settings]\nAppId=480\nRealAppId=2001120\n", encoding="utf-8"
    )
    assert _read_local_steam_appid(g2_dir) == "2001120"

    g3_dir = tmp_path / "Cuphead"
    (g3_dir / "Cuphead" / "Cuphead_Data" / "Plugins").mkdir(parents=True)
    (g3_dir / "Cuphead" / "Cuphead_Data" / "Plugins" / "settings.ini").write_text(
        "[Game]\nAppId=268910\n", encoding="utf-8"
    )
    assert _read_local_steam_appid(g3_dir) == "268910"

    # Unreal Engine Engine/Binaries/ThirdParty/Steamworks/Steamv*/Win64/steam_settings/steam_appid.txt
    g4_dir = tmp_path / "Drunken Goddess Reflux"
    sw_dir = g4_dir / "PUKEY_GODDESS_SHOT_TRICK" / "Engine" / "Binaries" / "ThirdParty" / "Steamworks" / "Steamv164" / "Win64" / "steam_settings"
    sw_dir.mkdir(parents=True)
    (sw_dir / "steam_appid.txt").write_text("3100550\n", encoding="utf-8")
    assert _read_local_steam_appid(g4_dir) == "3100550"

    g_spacewar = tmp_path / "SpacewarMod"
    g_spacewar.mkdir()
    (g_spacewar / "steam_appid.txt").write_text("480\n", encoding="utf-8")
    assert _read_local_steam_appid(g_spacewar) is None

    # 3. sync_appid_directory links unlinked game offline and imports wrapped JSON saves!
    saves_root = tmp_path / "LocalSaves"
    (saves_root / "1245620").mkdir(parents=True)
    (saves_root / "1245620" / "achievements.json").write_text(
        json.dumps({"achievements": {"ACH_MARGIT": {"earned": True, "earned_time": 1700000000}}}),
        encoding="utf-8",
    )

    db_path = tmp_path / "nested_appid.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Elden Ring")
        add_executable(conn, gid, install_dir=str(g1_dir))
        synced = sync_appid_directory(conn, saves_root)
        assert len(synced) == 1
        assert synced[0][0] == gid
        assert synced[0][2] == "1245620"
        assert synced[0][3].newly_unlocked == 1
    finally:
        conn.close()


def test_keyless_steam_public_catalog_and_duplicate_appid_unification(tmp_path: Path) -> None:
    from achievement_tracker.adapters import HttpResponse
    from achievement_tracker.adapters.steam import fetch_steam_public_catalog
    from achievement_tracker.discovery import DiscoveredGame, register_discovered
    from achievement_tracker.plugins import set_plugin_enabled
    from achievement_tracker.registry import find_game, list_games, set_external_id

    # 1. Keyless public Steam catalog fetches full achievement list with zero API key
    set_plugin_enabled(tmp_path, "steam", True)
    sample_payload = json.dumps(
        {
            "response": {
                "achievements": [
                    {
                        "internal_name": "ACH_ONE",
                        "localized_name": "First Drink",
                        "localized_desc": "Clear Stage 1",
                        "hidden": True,
                        "player_percent_unlocked": "12.5",
                        "icon": "abc123.jpg",
                        "icon_gray": "def456.jpg",
                    }
                ]
            }
        }
    ).encode("utf-8")

    class _FakeHttp:
        def get(self, url: str, headers=None):
            assert "key=" not in url
            assert "appid=123456" in url
            return HttpResponse(status=200, body=sample_payload)

    items = fetch_steam_public_catalog(app_id="123456", data_dir=tmp_path, fetcher=_FakeHttp())
    assert len(items) == 1
    assert items[0].key == "ACH_ONE"
    assert items[0].title == "First Drink"
    assert items[0].description == "Clear Stage 1"
    assert items[0].is_hidden is True
    assert items[0].rarity_percent == 12.5
    assert items[0].icon_url and items[0].icon_url.endswith("/123456/abc123.jpg")

    # 2. register_discovered unifies alternate-title games sharing the same Steam AppID (zero duplicates!)
    db_path = tmp_path / "dedup_appid.db"
    gdir = tmp_path / "Pukey Goddess Shot Trick"
    gdir.mkdir()
    exe = gdir / "game.exe"
    exe.write_bytes(b"MZ")
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Drunken Goddess Reflux")
        set_external_id(conn, gid, "steam", "3100550")
        reg = register_discovered(
            conn,
            [
                DiscoveredGame(
                    title="Pukey Goddess Shot Trick",
                    title_source="folder",
                    install_dir=gdir,
                    primary_exe=exe,
                    candidate_exes=(exe,),
                    launcher="PC Folder",
                    steam_appid="3100550",
                )
            ],
        )
        assert reg.added == []
        assert len(list_games(conn)) == 1
        # Alternate name is now saved as an alias pointing to Drunken Goddess Reflux
        resolved = find_game(conn, "Pukey Goddess Shot Trick")
        assert resolved is not None and resolved.id == gid
    finally:
        conn.close()


def test_replay_runs_reunlock_without_touching_permanent_progress(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.runs import record_active_run_unlocks_by_keys
    from achievement_tracker.unlocks import record_imported_achievements

    db_path = tmp_path / "runs_test.db"
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Bloodborne", clock=lambda: t0)
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("bb_plat", "Bloodborne", "All trophies", True, t0, platform="psn", grade="platinum"),
                ImportedAchievement("bb_1", "Father Gascoigne", "Defeat Gascoigne", True, t0, platform="psn", grade="bronze"),
                ImportedAchievement("bb_2", "Vicar Amelia", "Defeat Amelia", True, t0, platform="psn", grade="silver"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
            clock=lambda: t0,
        )
        aids = {
            r["key"]: int(r["id"])
            for r in conn.execute("SELECT id, key FROM achievements WHERE game_id = ?", (gid,))
        }
    finally:
        conn.close()

    t1 = datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc)
    srv = make_server(db_path, port=0, clock=lambda: t1)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        host = f"127.0.0.1:{srv.server_address[1]}"
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request("GET", "/api/csrf", headers={"Host": host})
        tok = json.loads(c.getresponse().read())["csrf_token"]

        def _post(path: str, payload: dict) -> tuple[int, dict]:
            b = json.dumps(payload).encode("utf-8")
            c.request(
                "POST",
                path,
                body=b,
                headers={
                    "Host": host,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(b)),
                    "X-CSRF-Token": tok,
                },
            )
            r = c.getresponse()
            return r.status, json.loads(r.read())

        st, sdoc = _post("/api/actions/start-run", {"game_id": gid, "name": "NG+ Run"})
        assert st == 200 and sdoc["run"]["name"] == "NG+ Run"
        run_id = sdoc["run"]["id"]

        # Re-unlock first trophy
        st1, d1 = _post(
            "/api/actions/toggle-run-unlock",
            {"run_id": run_id, "achievement_id": aids["bb_1"], "unlocked": True},
        )
        assert st1 == 200 and d1["run_unlock_count"] == 1 and d1["platinum_awarded"] is None

        # Re-unlock final base trophy -> auto-awards Replay Platinum inside this run!
        st2, d2 = _post(
            "/api/actions/toggle-run-unlock",
            {"run_id": run_id, "achievement_id": aids["bb_2"], "unlocked": True},
        )
        assert st2 == 200 and d2["run_unlock_count"] == 3
        assert d2["platinum_awarded"] is not None and d2["platinum_awarded"]["title"] == "Bloodborne"

        # GET /api/games/<id>/runs returns run with all 3 re-unlocked IDs
        c.request("GET", f"/api/games/{gid}/runs", headers={"Host": host})
        rdoc = json.loads(c.getresponse().read())
        assert len(rdoc["runs"]) == 1 and rdoc["runs"][0]["unlock_count"] == 3

        # End and delete run -> permanent unlocks remain 100% intact!
        st_e, _ = _post("/api/actions/end-run", {"run_id": run_id})
        assert st_e == 200
        st_d, _ = _post("/api/actions/delete-run", {"run_id": run_id})
        assert st_d == 200
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)

    conn = open_database(db_path)
    try:
        # All 3 permanent unlocks untouched
        assert conn.execute("SELECT COUNT(*) FROM achievement_unlocks").fetchone()[0] == 3
        # Test auto-mirroring fresh local save unlocks (ignores pre-run timestamp, records post-run timestamp)
        from achievement_tracker.runs import list_game_runs, start_game_run

        run2 = start_game_run(conn, gid, name="Fresh Save", clock=lambda: t1)
        added = record_active_run_unlocks_by_keys(
            conn,
            gid,
            [
                ("bb_1", "2026-06-01T12:00:00.000Z"),  # older than run start -> ignored!
                ("bb_2", "2026-06-11T15:00:00.000Z"),  # after run start -> recorded!
            ],
            clock=lambda: t1,
        )
        assert added == 1
        runs_now = list_game_runs(conn, gid)
        assert runs_now[0].id == run2.id
        assert list(runs_now[0].unlocked_ids) == [aids["bb_2"]]
    finally:
        conn.close()


def test_auto_merge_duplicates_and_undo_last_merge(tmp_path: Path) -> None:
    """Auto-merge unifies true duplicates safely, preserves playtime/runs, guards reboots/sequels, and supports 1-click Undo."""
    import http.client
    import threading
    from datetime import datetime, timezone

    from achievement_tracker.db import open_database, transaction
    from achievement_tracker.playtime import set_game_platform_playtime
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import add_executable, add_game, list_games, set_external_id
    from achievement_tracker.runs import list_game_runs, start_game_run
    from achievement_tracker.server import make_server
    from achievement_tracker.unlocks import record_imported_achievements

    t0 = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        with transaction(conn):
            # 1. Same title with 'Trophies' suffix + same achievements (should merge -> keep FIFA 22)
            fifa_a = add_game(conn, "FIFA 22", clock=lambda: t0)
            fifa_b = add_game(conn, "FIFA 22 Trophies", clock=lambda: t0)
            set_external_id(conn, fifa_a, "steam", "1506830", clock=lambda: t0)
            set_external_id(conn, fifa_b, "psn", "NPWR25179_00", clock=lambda: t0)

            # 2. Same 9 achievements + edition suffix (should merge -> keep Horizon Zero Dawn)
            hzd_a = add_game(conn, "Horizon Zero Dawn", clock=lambda: t0)
            hzd_b = add_game(conn, "Horizon Zero Dawn™ Complete Edition", clock=lambda: t0)

            # 3. Identical install_dir (should merge -> keep Avatar: Frontiers of Pandora)
            av_a = add_game(conn, "Avatar: Frontiers of Pandora", clock=lambda: t0)
            av_b = add_game(conn, "AFOP", clock=lambda: t0)
            add_executable(conn, av_a, install_dir=r"F:\Games\AFOP", clock=lambda: t0)
            add_executable(conn, av_b, install_dir=r"F:\Games\AFOP", clock=lambda: t0)

            # 4. GUARD: Reboot with same base title + 'Trophies' but 0% trophy overlap (MUST NOT merge!)
            gow_2018 = add_game(conn, "God of War", clock=lambda: t0)
            gow_2005 = add_game(conn, "God of War® Trophies", clock=lambda: t0)

            # 5. GUARD: Annual sequels sharing 9 achievement titles (MUST NOT merge!)
            nba_21 = add_game(conn, "NBA 2K21", clock=lambda: t0)
            nba_22 = add_game(conn, "NBA 2K22", clock=lambda: t0)

        def _add_items(gid: int, plat: str, titles: list[str], unlocked: int = 0) -> None:
            items = [
                ImportedAchievement(
                    key=f"{plat}_{i}",
                    title=ttl,
                    description="",
                    achieved=(i < unlocked),
                    unlocked_at=(t0 if i < unlocked else None),
                    platform=plat,
                )
                for i, ttl in enumerate(titles)
            ]
            record_imported_achievements(
                conn,
                game_id=gid,
                items=items,
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id=plat,
                clock=lambda: t0,
            )

        fifa_titles = [f"FIFA Goal Milestone {i}" for i in range(10)]
        _add_items(fifa_a, "steam", fifa_titles, unlocked=4)
        _add_items(fifa_b, "psn", fifa_titles, unlocked=2)
        set_game_platform_playtime(conn, fifa_b, "psn", 18000.0, clock=lambda: t0)  # 5h on PSN
        start_game_run(conn, fifa_b, name="PSN Replay", clock=lambda: t0)

        hzd_titles = [f"Machine Hunter Trophy {i}" for i in range(10)]
        _add_items(hzd_a, "psn", hzd_titles, unlocked=3)
        _add_items(hzd_b, "steam", hzd_titles, unlocked=1)

        _add_items(av_a, "steam", [f"Pandora Explorer {i}" for i in range(6)], unlocked=1)

        _add_items(gow_2018, "psn", [f"Norse Realm Trophy {i}" for i in range(6)], unlocked=2)
        _add_items(gow_2005, "psn", [f"Olympus Blades Trophy {i}" for i in range(6)], unlocked=1)

        nba_titles = [f"Triple Double Career {i}" for i in range(9)]
        _add_items(nba_21, "psn", nba_titles, unlocked=1)
        _add_items(nba_22, "psn", nba_titles, unlocked=1)
    finally:
        conn.close()

    srv = make_server(db_path, port=0, clock=lambda: t0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        host = f"127.0.0.1:{port}"
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        def _post(path: str, payload: dict) -> tuple[int, dict]:
            c.request(
                "POST",
                path,
                body=json.dumps(payload).encode("utf-8"),
                headers={
                    "Host": host,
                    "Origin": f"http://{host}",
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf,
                },
            )
            r = c.getresponse()
            return r.status, json.loads(r.read())

        st, data = _post("/api/actions/auto-merge-duplicates", {})
        assert st == 200 and data["ok"] is True
        assert data["groups_merged"] == 3
        assert data["games_removed"] == 3
        assert data["can_undo"] is True

        # Verify merged state + preserved PSN playtime & Replay Run + guarded games untouched!
        conn = open_database(db_path)
        try:
            names = {g.name for g in list_games(conn)}
            assert "FIFA 22" in names and "FIFA 22 Trophies" not in names
            assert "Horizon Zero Dawn" in names and "Horizon Zero Dawn™ Complete Edition" not in names
            assert "Avatar: Frontiers of Pandora" in names and "AFOP" not in names
            # Guards: must NOT have merged God of War 2018/2005 or NBA 2K21/2K22
            assert "God of War" in names and "God of War® Trophies" in names
            assert "NBA 2K21" in names and "NBA 2K22" in names

            # Check FIFA 22 preserved source's 5h PSN playtime and Replay Run!
            pt_row = conn.execute(
                "SELECT playtime_seconds FROM game_platform_playtime WHERE game_id = ? AND platform = 'psn'",
                (fifa_a,),
            ).fetchone()
            assert pt_row is not None and float(pt_row["playtime_seconds"]) == 18000.0
            runs = list_game_runs(conn, fifa_a)
            assert len(runs) == 1 and runs[0].name == "PSN Replay"
        finally:
            conn.close()

        # Undo Last Merge restores all 10 original games!
        st_u, du = _post("/api/actions/undo-last-merge", {})
        assert st_u == 200 and du["ok"] is True
        conn = open_database(db_path)
        try:
            names_after_undo = {g.name for g in list_games(conn)}
            assert len(names_after_undo) == 10
            assert "FIFA 22 Trophies" in names_after_undo
            assert "AFOP" in names_after_undo
        finally:
            conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)






