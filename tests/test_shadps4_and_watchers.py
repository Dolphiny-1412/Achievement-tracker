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


def _build_tropusr_dat(entries: list[tuple[int, int, int]]) -> bytes:
    """Build a spec-accurate big-endian RPCS3/PS3 TROPUSR.DAT with Table Type 6 entries."""
    # File header: 0x30 bytes (magic=0x818F54AD, unk1=0x10000, tables_count=1, unk2=0, pad=32B)
    header = struct.pack(">IIII", 0x818F54AD, 0x00010000, 1, 0) + (b"\x00" * 32)
    entry_size = 0x70
    table_offset = 0x30 + 0x20
    # Table header: 0x20 bytes (type=6, entry_size=0x70, seq=1, count, offset, reserved)
    table_hdr = struct.pack(">IIIIQQ", 6, entry_size, 1, len(entries), table_offset, 0)
    body = bytearray()
    for seq, (tid, state, unix_ts) in enumerate(entries):
        ps3_usec = (unix_ts + 62135596800) * 1_000_000 if unix_ts > 0 else 0
        e_hdr = struct.pack(">IIII", 6, entry_size - 0x10, seq, 0)
        e_data = struct.pack(">IIIIQQ", tid, state, 0, 0, ps3_usec, ps3_usec)
        pad = b"\x00" * (entry_size - len(e_hdr) - len(e_data))
        body.extend(e_hdr + e_data + pad)
    return header + table_hdr + bytes(body)


def _write_rpcs3_demons_souls(base: Path, *, phalanx_unlocked: bool) -> Path:
    tdir = base / "dev_hdd0" / "home" / "00000001" / "trophy" / "NPWR00523_00"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "TROP000.PNG").write_bytes(_TINY_PNG)
    (tdir / "TROP001.PNG").write_bytes(_TINY_PNG)
    (tdir / "ICON0.PNG").write_bytes(_TINY_PNG)
    (tdir / "TROPCONF.SFM").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<trophyconf version="1.1">
  <npcommid>NPWR00523_00</npcommid>
  <title-name>Demon's Souls</title-name>
  <trophy id="000" hidden="no" ttype="P" pid="0">
    <name>Toughest Soul Trophy</name>
    <detail>All Trophies Obtained</detail>
  </trophy>
  <trophy id="001" hidden="yes" ttype="B" pid="0">
    <name>Phalanx's Trophy</name>
    <detail>Slayer of Demon Phalanx</detail>
  </trophy>
</trophyconf>
""",
        encoding="utf-8",
    )
    dat = _build_tropusr_dat(
        [
            (0, 0, 0),
            (1, 1 if phalanx_unlocked else 0, 1734150000 if phalanx_unlocked else 0),
        ]
    )
    (tdir / "TROPUSR.DAT").write_bytes(dat)
    return tdir


def test_rpcs3_parse_sync_live_watch_cli_and_api(tmp_path: Path, capsys) -> None:
    from achievement_tracker.rpcs3 import RPCS3Error, parse_rpcs3_trophy_dir, parse_tropusr_dat

    rpcs3_root = tmp_path / "rpcs3"
    tdir = _write_rpcs3_demons_souls(rpcs3_root, phalanx_unlocked=False)

    parsed = parse_rpcs3_trophy_dir(tdir)
    assert parsed.title == "Demon's Souls"
    assert parsed.np_comm_id == "NPWR00523_00"
    assert len(parsed.achievements) == 2
    assert parsed.achievements[0].grade == "platinum"
    assert parsed.achievements[1].is_hidden is True
    assert parsed.achievements[1].achieved is False

    # Bad magic rejected cleanly
    bad_dat = tmp_path / "BAD.DAT"
    bad_dat.write_bytes(b"\x00" * 64)
    with pytest.raises(RPCS3Error, match="magic"):
        parse_tropusr_dat(bad_dat)

    # CLI import-rpcs3 --watch
    db_path = tmp_path / "tracker.db"
    rc = cli.main(["--db", str(db_path), "import-rpcs3", "--dir", str(rpcs3_root), "--watch"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Demon's Souls" in out and "2 trophies" in out and "0 newly unlocked" in out

    # LiveWatcherManager catches live TROPUSR.DAT unlock
    conn = open_database(db_path)
    try:
        cfg = load_watcher_config(tmp_path)
        assert len(cfg.rpcs3_dirs) == 1
        mgr = LiveWatcherManager(
            config=cfg,
            include_default_shadps4=False,
            cache_root=tmp_path / "cache" / "icons",
        )
        assert mgr.poll(conn) == []
        time.sleep(0.02)
        _write_rpcs3_demons_souls(rpcs3_root, phalanx_unlocked=True)
        # Bump size slightly by appending 4 trailing bytes (or mtime changed after sleep)
        hits = mgr.poll(conn)
        assert len(hits) == 1
        assert hits[0].source == "rpcs3"
        assert hits[0].game_name == "Demon's Souls"
        assert hits[0].newly_unlocked == 1
        unlocks = list_unlocks(conn, game_id=hits[0].game_id)
        assert len(unlocks) == 1
        assert unlocks[0].title == "Phalanx's Trophy"
        assert unlocks[0].source == "emulator"
        assert unlocks[0].unlocked_at.startswith("2024-12-14T")
    finally:
        conn.close()


def test_generic_json_map_and_ini_map_watchers_with_catalog_enrichment(tmp_path: Path, capsys) -> None:
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.unlocks import record_imported_achievements

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Starfall Outpost")
        # Seed a locked catalog entry (simulating e.g. imported schema definitions)
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement(
                    key="ACH_ORBITAL_RELAY",
                    title="Orbital Relay Restored",
                    description="Reconnect Sector 7 communications.",
                    achieved=False,
                    platform="steam",
                    grade="gold",
                    is_hidden=False,
                ),
                ImportedAchievement(
                    key="ACH_SECRET_VAULT",
                    title="Secret Vault",
                    description="Open the hidden archive.",
                    achieved=False,
                    platform="steam",
                    grade="silver",
                    is_hidden=True,
                ),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
    finally:
        conn.close()

    # 1. User-pointed json_map file containing machine keys + earned state + timestamps
    json_state = tmp_path / "local_achievements.json"
    json_state.write_text(
        json.dumps(
            {
                "ACH_ORBITAL_RELAY": {"earned": True, "earned_time": 1734160000},
                "ACH_SECRET_VAULT": {"earned": False, "earned_time": 0},
            }
        ),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "--db",
                str(db_path),
                "watch-file",
                "add",
                "--id",
                "sf_json",
                "--game",
                "Starfall Outpost",
                "--path",
                str(json_state),
                "--format",
                "json_map",
                "--sync",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "1 newly unlocked" in out

    # 2. User-pointed ini_map file unlocking the second achievement
    ini_state = tmp_path / "local_achievements.ini"
    ini_state.write_text(
        "[Header]\nCount = 2\n\n[ACH_SECRET_VAULT]\nAchieved = 1\nUnlockTime = 1734165000\n",
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "--db",
                str(db_path),
                "watch-file",
                "add",
                "--id",
                "sf_ini",
                "--game",
                "Starfall Outpost",
                "--path",
                str(ini_state),
                "--format",
                "ini_map",
                "--sync",
            ]
        )
        == 0
    )
    out2 = capsys.readouterr().out
    assert "1 newly unlocked" in out2

    # Verify catalog enrichment preserved pretty titles/descriptions/grades under honest game_connector source
    conn = open_database(db_path)
    try:
        unlocks = list_unlocks(conn)
        by_key = {u.key: u for u in unlocks}
        assert by_key["ACH_ORBITAL_RELAY"].title == "Orbital Relay Restored"
        assert by_key["ACH_ORBITAL_RELAY"].grade == "gold"
        assert by_key["ACH_ORBITAL_RELAY"].source == "game_connector"
        assert by_key["ACH_ORBITAL_RELAY"].verification_level == "connector_reported"
        assert by_key["ACH_SECRET_VAULT"].title == "Secret Vault"
        assert by_key["ACH_SECRET_VAULT"].grade == "silver"
    finally:
        conn.close()

    # Verify list & remove commands
    assert cli.main(["--db", str(db_path), "watch-file", "list"]) == 0
    list_out = capsys.readouterr().out
    assert "sf_json" in list_out and "sf_ini" in list_out
    assert cli.main(["--db", str(db_path), "watch-file", "remove", "--id", "sf_ini"]) == 0
    assert len(load_watcher_config(tmp_path).file_watchers) == 1


def test_watch_file_dashboard_api_add_sync_remove_and_csrf(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "Anomalous Coffee Machine")
    conn.close()

    ach_file = tmp_path / "achievements.json"
    ach_file.write_text(
        json.dumps({"ACH_ESPRESSO": {"earned": True, "earned_time": 1734200000}}),
        encoding="utf-8",
    )

    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        host = f"127.0.0.1:{port}"
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        # Without CSRF token -> 403
        bad_body = json.dumps({"game_id": gid, "file_path": str(ach_file)}).encode()
        c.request(
            "POST",
            "/api/actions/add-watch-file",
            body=bad_body,
            headers={"Host": host, "Origin": f"http://{host}", "Content-Type": "application/json", "Content-Length": str(len(bad_body))},
        )
        assert c.getresponse().status == 403
        c.close()

        # Reopen after 403 and add watcher with auto format detection
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        add_body = json.dumps({"game_id": gid, "file_path": str(ach_file), "format": "auto"}).encode()
        c.request(
            "POST",
            "/api/actions/add-watch-file",
            body=add_body,
            headers={
                "Host": host,
                "Origin": f"http://{host}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(add_body)),
            },
        )
        r_add = c.getresponse()
        assert r_add.status == 200
        added = json.loads(r_add.read())
        assert added["ok"] is True
        assert added["format"] == "json_map"
        assert added["exists"] is True
        assert added["newly_unlocked"] == 1
        wid = added["id"]

        # GET /api/watchers lists the saved watcher
        c.request("GET", "/api/watchers", headers={"Host": host})
        r_list = c.getresponse()
        assert r_list.status == 200
        listed = json.loads(r_list.read())
        assert len(listed["file_watchers"]) == 1
        assert listed["file_watchers"][0]["id"] == wid
        assert listed["file_watchers"][0]["exists"] is True

        # Update the watched file and hit POST /api/actions/sync-watch-file
        ach_file.write_text(
            json.dumps(
                {
                    "ACH_ESPRESSO": {"earned": True, "earned_time": 1734200000},
                    "ACH_LATTE": {"earned": True, "earned_time": 1734200500},
                }
            ),
            encoding="utf-8",
        )
        sync_body = json.dumps({"id": wid}).encode()
        c.request(
            "POST",
            "/api/actions/sync-watch-file",
            body=sync_body,
            headers={
                "Host": host,
                "Origin": f"http://{host}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(sync_body)),
            },
        )
        r_sync = c.getresponse()
        assert r_sync.status == 200
        synced = json.loads(r_sync.read())
        assert synced["newly_unlocked"] == 1
        assert synced["already_unlocked"] == 1

        # Remove watcher via POST /api/actions/remove-watch-file
        rm_body = json.dumps({"id": wid}).encode()
        c.request(
            "POST",
            "/api/actions/remove-watch-file",
            body=rm_body,
            headers={
                "Host": host,
                "Origin": f"http://{host}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(rm_body)),
            },
        )
        r_rm = c.getresponse()
        assert r_rm.status == 200
        assert json.loads(r_rm.read())["removed"] == wid

        c.request("GET", "/api/watchers", headers={"Host": host})
        r_empty = c.getresponse()
        assert r_empty.status == 200
        assert json.loads(r_empty.read())["file_watchers"] == []
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_live_watcher_hot_reloads_watchers_json(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        add_game(conn, "Drunken Goddess Reflux")
        mgr = LiveWatcherManager(config_dir=tmp_path, include_default_shadps4=False)
        assert mgr.poll(conn) == []

        # Save a new watcher to watchers.json AFTER LiveWatcherManager started
        ach_file = tmp_path / "achievements.ini"
        ach_file.write_text("[ACH_FIRST_POUR]\nAchieved = 1\n", encoding="utf-8")
        save_watcher_config(
            tmp_path,
            parse_watcher_config(
                {
                    "schema_version": 1,
                    "file_watchers": [
                        {
                            "id": "dgr_ini",
                            "game": "Drunken Goddess Reflux",
                            "file_path": str(ach_file),
                            "format": "ini_map",
                        }
                    ],
                }
            ),
        )
        hits = mgr.poll(conn)
        assert len(hits) == 1
        assert hits[0].source == "file_watcher"
        assert hits[0].newly_unlocked == 1
    finally:
        conn.close()


def test_temporary_self_reported_toggle_awards_zero_xp_and_upgrades_when_verified(
    tmp_path: Path,
) -> None:
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.scoring import load_profile_score
    from achievement_tracker.unlocks import record_imported_achievements

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "Standalone RPG")
    # Seed 5 locked catalog achievements (enough for mastery bonus if all verified)
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement(f"A{i}", f"Quest {i}", None, False, platform="steam", grade="gold")
            for i in range(5)
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
    )
    aids = [int(r[0]) for r in conn.execute("SELECT id FROM achievements ORDER BY id")]
    conn.close()

    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        host = f"127.0.0.1:{port}"
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        def _post(path: str, payload: dict) -> tuple[int, dict]:
            b = json.dumps(payload).encode()
            c.request(
                "POST",
                path,
                body=b,
                headers={
                    "Host": host,
                    "Origin": f"http://{host}",
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf,
                    "Content-Length": str(len(b)),
                },
            )
            resp = c.getresponse()
            return resp.status, json.loads(resp.read())

        # Temporarily unlock all 5 as self-reported -> must grant 0 XP and 0 mastery bonus!
        for aid in aids:
            st, data = _post("/api/actions/toggle-achievement", {"achievement_id": aid, "unlocked": True})
            assert st == 200 and data["changed"] is True and data["xp_awarded"] == 0
            assert data["verification_level"] == "self_reported"

        conn = open_database(db_path)
        try:
            sc = load_profile_score(conn)
            assert sc.total_xp == 0
            assert sc.completed_games == 0
            assert sc.mastery_bonus_xp == 0
        finally:
            conn.close()

        # Undo one self-reported unlock -> succeeds
        st_undo, undo_data = _post("/api/actions/toggle-achievement", {"achievement_id": aids[0], "unlocked": False})
        assert st_undo == 200 and undo_data["changed"] is True and undo_data["unlocked"] is False

        # Now real verified import arrives for A1 (which was self_reported) -> upgrades cleanly & grants XP!
        conn = open_database(db_path)
        try:
            imp = record_imported_achievements(
                conn,
                game_id=gid,
                items=[ImportedAchievement("A1", "Quest 1", None, True, platform="steam", grade="gold")],
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="steam",
            )
            assert imp.newly_unlocked == 1
            sc_after = load_profile_score(conn)
            assert sc_after.total_xp == 90
        finally:
            conn.close()

        # Trying to undo the now-verified unlock A1 must be rejected (400)
        st_bad, err_data = _post("/api/actions/toggle-achievement", {"achievement_id": aids[1], "unlocked": False})
        assert st_bad == 400
        assert "verified" in err_data["error"].lower()

        # Emulator import with watch=true saves folder into watchers.json
        rpcs3_root = tmp_path / "rpcs3"
        _write_rpcs3_demons_souls(rpcs3_root, phalanx_unlocked=True)
        st_r, r_data = _post("/api/actions/import-rpcs3", {"directory": str(rpcs3_root), "watch": True})
        assert st_r == 200 and r_data["watching"] is True and r_data["catalogs_found"] == 1

        c.request("GET", "/api/watchers", headers={"Host": host})
        w_data = json.loads(c.getresponse().read())
        assert len(w_data["rpcs3_dirs"]) == 1
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_showcase_status_mastery_appid_dir_and_hint_export(tmp_path: Path) -> None:
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import set_external_id
    from achievement_tracker.unlocks import record_imported_achievements

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "Drunken Goddess Reflux")
    set_external_id(conn, gid, "steam", "4150720")
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement(f"A{i}", f"Trophy {i}", f"Desc {i}", i < 4, platform="steam", rarity_percent=float(i + 1))
            for i in range(5)
        ]
        + [
            ImportedAchievement(f"B{i}", f"Extra {i}", None, False, platform="steam", rarity_percent=40.0)
            for i in range(3)
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
    )
    aids = [int(r[0]) for r in conn.execute("SELECT id FROM achievements ORDER BY id")]
    conn.close()

    # Create a generic AppID parent folder with 4150720/achievements.json unlocking B0
    appid_root = tmp_path / "local_ach_root"
    sub = appid_root / "4150720"
    sub.mkdir(parents=True)
    (sub / "achievements.json").write_text(
        json.dumps({"B0": {"earned": True, "earned_time": 1734300000}}),
        encoding="utf-8",
    )

    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        host = f"127.0.0.1:{port}"
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]

        def _post(path: str, payload: dict) -> tuple[int, dict]:
            b = json.dumps(payload).encode()
            c.request(
                "POST",
                path,
                body=b,
                headers={
                    "Host": host,
                    "Origin": f"http://{host}",
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf,
                    "Content-Length": str(len(b)),
                },
            )
            resp = c.getresponse()
            return resp.status, json.loads(resp.read())

        # 1. Set game status tag & reject invalid status
        st, s_data = _post("/api/actions/set-game-status", {"game_id": gid, "status": "playing"})
        assert st == 200 and s_data["status"] == "playing"
        st_bad, _ = _post("/api/actions/set-game-status", {"game_id": gid, "status": "bogus"})
        assert st_bad == 400

        # 2. Pin 6 trophies, verify 7th is refused, unpin 1
        for aid in aids[:6]:
            st_p, p_data = _post("/api/actions/toggle-pin", {"achievement_id": aid, "pinned": True})
            assert st_p == 200 and p_data["pinned"] is True
        st_7, _ = _post("/api/actions/toggle-pin", {"achievement_id": aids[6], "pinned": True})
        assert st_7 == 400
        st_u, u_data = _post("/api/actions/toggle-pin", {"achievement_id": aids[5], "pinned": False})
        assert st_u == 200 and u_data["pinned"] is False

        # 3. Bulk AppID folder watcher syncs 4150720/achievements.json automatically
        st_d, d_data = _post("/api/actions/add-appid-dir", {"directory": str(appid_root), "sync": True})
        assert st_d == 200 and d_data["games_synced"] == 1 and d_data["total_newly_unlocked"] == 1

        # 4. Summary exposes status, pinned_showcase (5), rarest_unlocks, closest_to_mastery (5/8 = 62.5%)
        c.request("GET", "/api/summary", headers={"Host": host})
        summary = json.loads(c.getresponse().read())
        assert summary["games"][0]["status"] == "playing"
        assert len(summary["pinned_showcase"]) == 5
        assert summary["rarest_unlocks"][0]["rarity_percent"] == 1.0
        assert len(summary["closest_to_mastery"]) == 1
        assert summary["closest_to_mastery"][0]["unlock_count"] == 5
        assert summary["closest_to_mastery"][0]["remaining"] == 3

        # 5. Hint export endpoint returns valid schema_version=1 hint pack
        c.request("GET", f"/api/hints/export?game_id={gid}", headers={"Host": host})
        r_exp = c.getresponse()
        assert r_exp.status == 200
        pack = json.loads(r_exp.read())
        assert pack["schema_version"] == 1 and pack["game"] == "Drunken Goddess Reflux"

        # 6. LiveWatcherManager hot-reloads appid_dirs and picks up a new unlock in 4150720/achievements.json
        conn2 = open_database(db_path)
        try:
            mgr = LiveWatcherManager(config_dir=tmp_path, include_default_shadps4=False)
            assert mgr.poll(conn2) == []  # B0 already unlocked
            (sub / "achievements.json").write_text(
                json.dumps(
                    {
                        "B0": {"earned": True, "earned_time": 1734300000},
                        "B1": {"earned": True, "earned_time": 1734300500},
                    }
                ),
                encoding="utf-8",
            )
            hits = mgr.poll(conn2)
            assert len(hits) == 1 and hits[0].newly_unlocked == 1
        finally:
            conn2.close()

        # 7. Remove watched AppID directory cleanly
        st_rm, _ = _post("/api/actions/remove-appid-dir", {"directory": str(appid_root)})
        assert st_rm == 200
        c.request("GET", "/api/watchers", headers={"Host": host})
        assert json.loads(c.getresponse().read())["appid_dirs"] == []
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_extended_watcher_formats_progress_install_dirs_and_force_exit_sync(tmp_path: Path) -> None:
    """Verify flat INI key=1/ts, CurProgress/MaxProgress, txt_lines, nested AppID dirs, install-dir scan, and forced exit sync."""
    from achievement_tracker.watchers import (
        FileWatchSpec,
        WatcherConfig,
        discover_appid_achievement_files,
        evaluate_file_watch_spec,
        sync_install_dir_achievements,
    )

    # 1. Flat [Achievements] INI with KEY = 1, KEY = unix_ts, and per-section CurProgress / MaxProgress
    ini_text = (
        "[Achievements]\n"
        "Count=2\n"
        "DefeatBoss = 1\n"
        "BeatWorld1 = 1734300000\n"
        "LockedOne = 0\n"
        "[ParryMaster]\n"
        "Achieved = 0\n"
        "CurProgress = 15\n"
        "MaxProgress = 20\n"
    )
    ini_items = {
        it.key: it
        for it in evaluate_file_watch_spec(
            FileWatchSpec("t_ini", "Demo", tmp_path / "achievements.ini", "ini_map"),
            ini_text.encode("utf-8"),
        )
    }
    assert ini_items["DefeatBoss"].achieved is True
    assert ini_items["BeatWorld1"].achieved is True and ini_items["BeatWorld1"].unlocked_at is not None
    assert ini_items["LockedOne"].achieved is False
    assert ini_items["ParryMaster"].achieved is False
    assert ini_items["ParryMaster"].progress_current == 15.0
    assert ini_items["ParryMaster"].progress_target == 20.0

    # 2. JSON map with progress/max_progress and unix timestamp shorthand
    json_text = json.dumps(
        {
            "ACH_COUNT": {"earned": False, "progress": 7, "max_progress": 10},
            "ACH_TS": 1734300500,
        }
    )
    json_items = {
        it.key: it
        for it in evaluate_file_watch_spec(
            FileWatchSpec("t_json", "Demo", tmp_path / "achievements.json", "json_map"),
            json_text.encode("utf-8"),
        )
    }
    assert json_items["ACH_COUNT"].progress_current == 7.0
    assert json_items["ACH_COUNT"].progress_target == 10.0
    assert json_items["ACH_TS"].achieved is True and json_items["ACH_TS"].unlocked_at is not None

    # 3. txt_lines format (bare keys, KEY=1, KEY=0, KEY=<unix_ts>, comments)
    txt_text = "# comment\nACH_A\nACH_B=1\nACH_C=0\nACH_D=1734300900\n"
    txt_items = {
        it.key: it
        for it in evaluate_file_watch_spec(
            FileWatchSpec("t_txt", "Demo", tmp_path / "achievements.txt", "txt_lines"),
            txt_text.encode("utf-8"),
        )
    }
    assert txt_items["ACH_A"].achieved is True
    assert txt_items["ACH_B"].achieved is True
    assert txt_items["ACH_C"].achieved is False
    assert txt_items["ACH_D"].achieved is True and txt_items["ACH_D"].unlocked_at is not None

    # 4. Depth-2 subfolder inside AppID directory (e.g. <root>/268910/remote/achievements.txt)
    appid_root = tmp_path / "appids"
    nested = appid_root / "268910" / "remote"
    nested.mkdir(parents=True)
    (nested / "achievements.txt").write_text("DefeatBoss\n", encoding="utf-8")
    discovered = discover_appid_achievement_files([appid_root])
    assert len(discovered) == 1
    assert discovered[0][0] == "268910" and discovered[0][2] == "txt_lines"

    # 5. Opt-in install_dir scanning + server /api/actions/set-watcher-options + forced exit re-poll
    db_path = tmp_path / "tracker.db"
    game_dir = tmp_path / "MyStandaloneGame"
    (game_dir / "stats").mkdir(parents=True)
    ach_file = game_dir / "stats" / "achievements.json"
    ach_file.write_text(json.dumps({"FIRST_WIN": {"earned": True, "earned_time": 1734301000}}), encoding="utf-8")

    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Standalone Quest")
        add_executable(conn, gid, install_dir=str(game_dir))
        res = sync_install_dir_achievements(conn)
        assert len(res) == 1 and res[0][2].newly_unlocked == 1

        # Verify force_game_ids forces re-read even if fingerprint was already cached
        mgr = LiveWatcherManager(
            config=WatcherConfig(scan_install_dirs=True),
            include_default_shadps4=False,
        )
        assert mgr.poll(conn) == []  # caches current fingerprint
        # Rewrite same size + manually verify force_game_ids re-reads
        ach_file.write_text(
            json.dumps(
                {
                    "FIRST_WIN": {"earned": True, "earned_time": 1734301000},
                    "SECOND_WIN": {"earned": True, "earned_time": 1734302000},
                }
            ),
            encoding="utf-8",
        )
        hits = mgr.poll(conn, force_game_ids=[gid])
        assert len(hits) == 1 and hits[0].newly_unlocked == 1
    finally:
        conn.close()

    # 6. /api/actions/set-watcher-options persists scan_install_dirs cleanly
    import http.client

    srv = make_server(db_path, port=0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        host = f"127.0.0.1:{port}"
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/csrf", headers={"Host": host})
        csrf = json.loads(c.getresponse().read())["csrf_token"]
        body = json.dumps({"scan_install_dirs": True, "sync": True}).encode("utf-8")
        c.request(
            "POST",
            "/api/actions/set-watcher-options",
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
        doc = json.loads(r.read())
        assert doc["scan_install_dirs"] is True and doc["games_synced"] == 1

        c.request("GET", "/api/watchers", headers={"Host": host})
        wdoc = json.loads(c.getresponse().read())
        assert wdoc["scan_install_dirs"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)

