from __future__ import annotations

import json
import struct
import threading
import time
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path

import pytest

from achievement_tracker import cli
from achievement_tracker.db import open_database
from achievement_tracker.processes import FakeProcessProvider, ProcessInfo
from achievement_tracker.registry import add_executable, add_game, set_external_id
from achievement_tracker.server import make_server
from achievement_tracker.shadps4 import (
    ShadPS4Error,
    discover_shadps4_trophy_xmls,
    parse_shadps4_trophy_xml,
    sync_shadps4_trophy_xml,
)
from achievement_tracker.unlocks import list_unlocks
from achievement_tracker.watchers import (
    LiveWatcherManager,
    WatcherConfigError,
    evaluate_file_watch_spec,
    load_watcher_config,
    parse_watcher_config,
    save_watcher_config,
)

# Minimal valid 1x1 PNG header + chunks for local icon verification tests.
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _vdf_str(key: str, val: str) -> bytes:
    return b"\x01" + key.encode() + b"\x00" + val.encode() + b"\x00"


def _vdf_int(key: str, val: int) -> bytes:
    return b"\x02" + key.encode() + b"\x00" + struct.pack("<i", val)


def _vdf_map(key: str, inner: bytes) -> bytes:
    return b"\x00" + key.encode() + b"\x00" + inner + b"\x08"


def _make_steam_bins(stats_dir: Path, acct_id: str, app_id: str, mask: int) -> Path:
    stats_dir.mkdir(parents=True, exist_ok=True)
    bit0 = _vdf_map(
        "0",
        _vdf_str("name", "ACH_FIRST_BOSS")
        + _vdf_map(
            "display",
            _vdf_map("name", _vdf_str("english", "First Boss"))
            + _vdf_map("desc", _vdf_str("english", "Defeat the opening guardian."))
            + _vdf_str("hidden", "1"),
        ),
    )
    stat_block = _vdf_map("1", _vdf_int("type", 4) + _vdf_map("bits", bit0))
    schema = _vdf_map(app_id, _vdf_map("stats", stat_block)) + b"\x08"
    (stats_dir / f"UserGameStatsSchema_{app_id}.bin").write_bytes(schema)

    user_entry = _vdf_map(
        "1",
        _vdf_int("data", mask)
        + _vdf_map("AchievementTimes", _vdf_int("0", 1734100000 if mask else 0)),
    )
    user_bin = stats_dir / f"UserGameStats_{acct_id}_{app_id}.bin"
    user_bin.write_bytes(_vdf_map("cache", user_entry) + b"\x08")
    return user_bin


def _write_bloodborne_trop_xml(base: Path, *, gascoigne_unlocked: bool) -> Path:
    tdir = base / "user" / "game_data" / "CUSA03173" / "trophy" / "trophy00"
    xml_path = tdir / "Xml" / "TROP.XML"
    icons_dir = tdir / "Icons"
    xml_path.parent.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)
    (icons_dir / "TROP000.PNG").write_bytes(_TINY_PNG)
    (icons_dir / "TROP001.PNG").write_bytes(_TINY_PNG)
    (icons_dir / "ICON0.PNG").write_bytes(_TINY_PNG)

    state = 'unlockstate="true" timestamp="1734120000"' if gascoigne_unlocked else 'unlockstate="false"'
    xml_path.write_text(
        f"""<?xml version="1.0" encoding="utf-8"?>
<trophyconf version="1.1">
  <npcommid>NPWR06753_00</npcommid>
  <title-name>Bloodborne</title-name>
  <trophy id="000" hidden="no" ttype="P" unlockstate="false">
    <name>Bloodborne</name>
    <detail>All trophies acquired. Hats off!</detail>
  </trophy>
  <trophy id="001" hidden="yes" ttype="B" {state}>
    <name>Father Gascoigne</name>
    <detail>Defeat the beast that once was Father Gascoigne.</detail>
  </trophy>
</trophyconf>
""",
        encoding="utf-8",
    )
    return xml_path


def test_shadps4_parse_sync_icons_and_live_unlock(tmp_path: Path) -> None:
    xml_path = _write_bloodborne_trop_xml(tmp_path / "shadPS4", gascoigne_unlocked=False)
    discovered = discover_shadps4_trophy_xmls([tmp_path / "shadPS4"])
    assert discovered == [xml_path]

    parsed = parse_shadps4_trophy_xml(xml_path)
    assert parsed.title == "Bloodborne"
    assert parsed.title_id == "CUSA03173"
    assert len(parsed.achievements) == 2
    assert parsed.achievements[0].grade == "platinum"
    assert parsed.achievements[1].is_hidden is True
    assert parsed.achievements[1].achieved is False

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        cache_root = tmp_path / "cache" / "icons"
        res1 = sync_shadps4_trophy_xml(conn, xml_path, cache_root=cache_root)
        assert res1.game_name == "Bloodborne"
        assert res1.summary.definitions_seen == 2
        assert res1.summary.newly_unlocked == 0
        assert res1.icons_cached == 2
        # Cover icon ICON0.PNG also cached onto games.icon_path
        game_icon = conn.execute("SELECT icon_path FROM games WHERE id = ?", (res1.game_id,)).fetchone()[0]
        assert game_icon and (cache_root / game_icon).is_file()

        # Simulate earning the trophy live in shadPS4
        _write_bloodborne_trop_xml(tmp_path / "shadPS4", gascoigne_unlocked=True)
        res2 = sync_shadps4_trophy_xml(conn, xml_path, cache_root=cache_root)
        assert res2.summary.newly_unlocked == 1
        unlocks = list_unlocks(conn, game_id=res1.game_id)
        assert len(unlocks) == 1
        assert unlocks[0].title == "Father Gascoigne"
        assert unlocks[0].source == "emulator"
        assert unlocks[0].origin == "emulator"
        assert unlocks[0].verification_level == "connector_reported"
        assert unlocks[0].icon_path and (cache_root / unlocks[0].icon_path).is_file()

        # Re-syncing is strictly idempotent
        res3 = sync_shadps4_trophy_xml(conn, xml_path, cache_root=cache_root)
        assert res3.summary.newly_unlocked == 0
        assert res3.summary.already_unlocked == 1
    finally:
        conn.close()


def test_shadps4_rejects_doctype_xxe(tmp_path: Path) -> None:
    evil = tmp_path / "TROP.XML"
    evil.write_text('<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><trophyconf/>', encoding="utf-8")
    with pytest.raises(ShadPS4Error, match="DOCTYPE"):
        parse_shadps4_trophy_xml(evil)


def test_declarative_file_watchers_json_ini_log(tmp_path: Path) -> None:
    cfg = parse_watcher_config(
        {
            "schema_version": 1,
            "file_watchers": [
                {
                    "id": "indie_json",
                    "game": "Hollow Garden",
                    "file_path": str(tmp_path / "save.json"),
                    "format": "json",
                    "rules": [
                        {
                            "key": "boss_1",
                            "title": "Ash Dragon",
                            "selector": "progress.bosses.ash_dragon",
                            "op": "truthy",
                            "grade": "gold",
                        },
                        {
                            "key": "coins_100",
                            "title": "Collector",
                            "selector": "stats.coins",
                            "op": "gte",
                            "value": 100,
                        },
                    ],
                },
                {
                    "id": "indie_ini",
                    "game": "Hollow Garden",
                    "file_path": str(tmp_path / "flags.ini"),
                    "format": "ini",
                    "rules": [
                        {
                            "key": "true_end",
                            "title": "True Ending",
                            "section": "Endings",
                            "option": "true",
                            "op": "equals",
                            "value": "yes",
                            "is_hidden": True,
                        }
                    ],
                },
                {
                    "id": "indie_log",
                    "game": "Hollow Garden",
                    "file_path": str(tmp_path / "player.log"),
                    "format": "text_log",
                    "rules": [
                        {
                            "key": "no_hit",
                            "title": "Untouched",
                            "op": "regex",
                            "pattern": r"STAGE_CLEAR damage=0\b",
                        }
                    ],
                },
            ],
        }
    )
    save_watcher_config(tmp_path, cfg)
    reloaded = load_watcher_config(tmp_path)
    assert len(reloaded.file_watchers) == 3

    json_res = evaluate_file_watch_spec(
        reloaded.file_watchers[0],
        json.dumps({"progress": {"bosses": {"ash_dragon": True}}, "stats": {"coins": 40}}).encode(),
    )
    assert [a.achieved for a in json_res] == [True, False]

    ini_res = evaluate_file_watch_spec(reloaded.file_watchers[1], b"[Endings]\ntrue = yes\n")
    assert ini_res[0].achieved is True and ini_res[0].is_hidden is True

    log_res = evaluate_file_watch_spec(
        reloaded.file_watchers[2], b"INFO boot\nINFO STAGE_CLEAR damage=0 time=42s\n"
    )
    assert log_res[0].achieved is True

    with pytest.raises(WatcherConfigError):
        parse_watcher_config({"schema_version": 99})


def test_live_watcher_manager_detects_steam_shadps4_and_save_changes(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        steam_gid = add_game(conn, "Nightreign")
        set_external_id(conn, steam_gid, "steam", "2622380")
        indie_gid = add_game(conn, "Hollow Garden")

        stats_dir = tmp_path / "steam_stats"
        user_bin = _make_steam_bins(stats_dir, "12345", "2622380", mask=0)

        shad_dir = tmp_path / "shadPS4"
        trop_xml = _write_bloodborne_trop_xml(shad_dir, gascoigne_unlocked=False)

        save_file = tmp_path / "save.json"
        save_file.write_text('{"boss_done": false}', encoding="utf-8")

        cfg = parse_watcher_config(
            {
                "schema_version": 1,
                "shadps4_dirs": [str(shad_dir)],
                "file_watchers": [
                    {
                        "id": "hg_save",
                        "game": "Hollow Garden",
                        "file_path": str(save_file),
                        "format": "json",
                        "rules": [
                            {
                                "key": "boss_done",
                                "title": "Guardian Cleared",
                                "selector": "boss_done",
                                "op": "truthy",
                            }
                        ],
                    }
                ],
            }
        )
        mgr = LiveWatcherManager(
            config=cfg,
            stats_dir=stats_dir,
            steam_id="76561197960278073",
            include_default_shadps4=False,
            cache_root=tmp_path / "cache" / "icons",
        )

        # First poll establishes baselines: 0 unlocks yet
        hits0 = mgr.poll(conn, active_game_ids=[steam_gid])
        assert hits0 == []

        # Second poll with no file modifications: 0 unlocks
        assert mgr.poll(conn, active_game_ids=[steam_gid]) == []

        # Mutate all three files (bump size/mtime so stat fingerprint changes)
        time.sleep(0.02)
        _make_steam_bins(stats_dir, "12345", "2622380", mask=1)
        _write_bloodborne_trop_xml(shad_dir, gascoigne_unlocked=True)
        save_file.write_text('{"boss_done": true, "extra": 1}', encoding="utf-8")

        hits1 = mgr.poll(conn, active_game_ids=[steam_gid])
        sources = {(h.source, h.game_name, h.newly_unlocked) for h in hits1}
        assert ("steam_local", "Nightreign", 1) in sources
        assert ("shadps4", "Bloodborne", 1) in sources
        assert ("file_watcher", "Hollow Garden", 1) in sources

        # Verify Steam local hidden flag propagated to achievements table
        hidden_flag = conn.execute(
            "SELECT is_hidden FROM achievements WHERE game_id = ? AND key = 'ACH_FIRST_BOSS'",
            (steam_gid,),
        ).fetchone()[0]
        assert hidden_flag == 1
        assert len(list_unlocks(conn, game_id=indie_gid)) == 1
    finally:
        conn.close()


def test_v1_events_feed_and_shadps4_server_action_and_cli(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "tracker.db"
    shad_dir = tmp_path / "shadPS4"
    _write_bloodborne_trop_xml(shad_dir, gascoigne_unlocked=True)

    # Test CLI import-shadps4 --watch
    rc = cli.main(["--db", str(db_path), "import-shadps4", "--dir", str(shad_dir), "--watch"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Bloodborne" in out and "1 newly unlocked" in out
    assert len(load_watcher_config(tmp_path).shadps4_dirs) == 1

    # Start loopback dashboard server and test /api/v1/events + /api/actions/import-shadps4
    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/v1/events", headers={"Host": f"127.0.0.1:{port}"})
        resp = c.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        assert data["api_version"] == 1
        assert len(data["events"]) == 1
        assert data["events"][0]["title"] == "Father Gascoigne"
        cursor = data["cursor"]

        # Polling with ?since=<cursor> returns no duplicate events
        c.request("GET", f"/api/v1/events?since={cursor}", headers={"Host": f"127.0.0.1:{port}"})
        resp2 = c.getresponse()
        assert resp2.status == 200
        assert json.loads(resp2.read())["events"] == []

        # CSRF-protected POST /api/actions/import-shadps4
        c.request("GET", "/api/csrf", headers={"Host": f"127.0.0.1:{port}"})
        csrf = json.loads(c.getresponse().read())["csrf_token"]
        body = json.dumps({"directory": str(shad_dir)}).encode()
        c.request(
            "POST",
            "/api/actions/import-shadps4",
            body=body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(body)),
            },
        )
        resp3 = c.getresponse()
        assert resp3.status == 200
        payload = json.loads(resp3.read())
        assert payload["ok"] is True
        assert payload["catalogs_found"] == 1
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_run_monitor_triggers_live_watcher_in_loop(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "Hollow Garden")
    add_executable(conn, gid, process_name="HollowGarden.exe")
    conn.close()

    save_file = tmp_path / "save.json"
    save_file.write_text('{"cleared": true}', encoding="utf-8")
    save_watcher_config(
        tmp_path,
        parse_watcher_config(
            {
                "schema_version": 1,
                "file_watchers": [
                    {
                        "id": "hg",
                        "game": "Hollow Garden",
                        "file_path": str(save_file),
                        "format": "json",
                        "rules": [
                            {"key": "clear", "title": "First Clear", "selector": "cleared", "op": "truthy"}
                        ],
                    }
                ],
            }
        ),
    )

    provider = FakeProcessProvider(
        [ProcessInfo(pid=101, name="HollowGarden.exe", exe_path=None, create_time=100.0)]
    )
    cli.run_monitor(
        db_path,
        provider,
        interval=0.05,
        grace=10.0,
        stop=threading.Event(),
        once=True,
        sync_steam_on_exit=False,
    )
    out = capsys.readouterr().out
    assert "live unlock [file_watcher] Hollow Garden: 1 new achievement(s)" in out
