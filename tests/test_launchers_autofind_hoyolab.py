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
            if "getUserGameRolesByCookieToken" in url:
                return HttpResponse(
                    200,
                    json.dumps(
                        {
                            "retcode": 0,
                            "data": {
                                "list": [
                                    {
                                        "game_uid": "1500123456",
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
