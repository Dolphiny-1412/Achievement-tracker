from __future__ import annotations

import json
import sqlite3
import struct
import threading
from http.client import HTTPConnection
from pathlib import Path

from achievement_tracker import cli
from achievement_tracker.db import open_database
from achievement_tracker.gog_local import read_gog_local_achievements, sync_gog_local_achievements
from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.portable import build_portable_bundle
from achievement_tracker.registry import add_game
from achievement_tracker.scoring import (
    MASTERY_BONUS_XP,
    UnlockScoreInput,
    compute_profile_score,
    level_from_points,
    load_profile_score,
    rank_for_level,
    xp_for_achievement,
)
from achievement_tracker.server import make_server
from achievement_tracker.tray import build_startup_command, build_tray_ico_bytes, write_tray_icon
from achievement_tracker.unlocks import record_imported_achievements, record_manual_achievement


def test_scoring_weights_level_curve_and_provenance_filter(tmp_path: Path, capsys) -> None:
    assert level_from_points(0) == (1, 0, 150)
    assert level_from_points(150) == (2, 0, 150)
    assert level_from_points(1350) == (10, 0, 300)
    assert level_from_points(13350) == (50, 0, 600)
    assert level_from_points(13950) == (51, 0, 600)

    sc = compute_profile_score(
        [
            UnlockScoreInput("platform_import", "platinum", 1),
            UnlockScoreInput("platform_import", "gold", 1),
            UnlockScoreInput("emulator", "silver", 2),
            UnlockScoreInput("tracker_auto", None, 2),
        ]
    )
    assert sc.total_points == 300 + 90 + 30 + 15
    assert sc.level == 3
    assert sc.points_by_source == {"platform_import": 390, "emulator": 30, "tracker_auto": 15}
    assert sc.points_by_game == {1: 390, 2: 45}

    official_only = compute_profile_score(
        [
            UnlockScoreInput("platform_import", "gold", 1),
            UnlockScoreInput("tracker_manual", None, 1),
        ],
        sources=["platform_import"],
    )
    assert official_only.total_points == 90
    assert official_only.total_unlocks == 1

    # DB + CLI score + /api/summary profile_score integration
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Bloodborne")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("p1", "Bloodborne", None, True, grade="platinum", platform="psn"),
                ImportedAchievement("g1", "Yharnam", None, True, grade="gold", platform="psn"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        record_manual_achievement(conn, game_id=gid, key="m1", title="BL4 Clear")
        loaded = load_profile_score(conn)
        # Platinum (300) + Gold (90) = 390 XP; self_reported manual unlock awards 0 XP
        assert loaded.total_points == 390
        assert loaded.points_by_source["tracker_manual"] == 0
    finally:
        conn.close()

    assert cli.main(["--db", str(db_path), "score"]) == 0
    out = capsys.readouterr().out
    assert "390 XP" in out and "Platinum 1" in out

    # Rarity-aware XP scaling + Rank + 100% Mastery Bonus
    assert xp_for_achievement(None, 0.8) == 120     # Ultra Rare floor
    assert xp_for_achievement("gold", 3.2) == 270   # 90 * 3.0
    assert xp_for_achievement(None, 10.0) == 60     # Very Rare floor
    assert xp_for_achievement(None, 25.0) == 35     # Rare floor
    assert xp_for_achievement(None, 80.0) == 15     # Common base
    assert rank_for_level(1) == "Explorer"
    assert rank_for_level(25) == "Curator"
    assert rank_for_level(105) == "Grandmaster"

    # 100% completing a >=5-achievement game grants +250 XP mastery bonus
    conn = open_database(db_path)
    try:
        g2 = add_game(conn, "Hollow Garden")
        record_imported_achievements(
            conn,
            game_id=g2,
            items=[
                ImportedAchievement(f"k{i}", f"Ach {i}", None, True, platform="steam", rarity_percent=50.0)
                for i in range(5)
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )
        sc2 = load_profile_score(conn)
        assert sc2.completed_games == 1
        assert sc2.mastery_bonus_xp == MASTERY_BONUS_XP
        assert sc2.total_xp == 390 + (5 * 15) + MASTERY_BONUS_XP
    finally:
        conn.close()

    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/summary", headers={"Host": f"127.0.0.1:{port}"})
        summary = json.loads(c.getresponse().read())
        assert summary["profile_score"]["total_xp"] == 390 + 75 + MASTERY_BONUS_XP
        assert summary["profile_score"]["rank"] == rank_for_level(summary["profile_score"]["level"])
        by_name = {g["name"]: g for g in summary["games"]}
        assert by_name["Bloodborne"]["score"] == 390
        assert by_name["Hollow Garden"]["score"] == 75 + MASTERY_BONUS_XP

        c.request("GET", "/api/v1/events", headers={"Host": f"127.0.0.1:{port}"})
        evts = json.loads(c.getresponse().read())["events"]
        manual_evts = [e for e in evts if e["source"] == "tracker_manual"]
        verified_evts = [e for e in evts if e["source"] != "tracker_manual"]
        assert manual_evts and all(e["xp"] == 0 for e in manual_evts)
        assert verified_evts and all(isinstance(e["xp"], int) and e["xp"] >= 15 for e in verified_evts)
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_tray_ico_generation_startup_cmd_and_portable_vbs(tmp_path: Path) -> None:
    ico = build_tray_ico_bytes()
    # Validate ICONDIR (reserved=0, type=1, count=1) + ICONDIRENTRY (32x32, 32bpp)
    reserved, itype, count = struct.unpack_from("<HHH", ico, 0)
    assert (reserved, itype, count) == (0, 1, 1)
    w, h, _cc, _r, _p, bpp, size, offset = struct.unpack_from("<BBBBHHII", ico, 6)
    assert (w, h, bpp, offset) == (32, 32, 32, 22)
    assert offset + size == len(ico)

    written = write_tray_icon(tmp_path / "cache" / "tray.ico")
    assert written.is_file() and written.stat().st_size == len(ico)

    # build_startup_command prefers sibling pythonw.exe when present
    fake_bin = tmp_path / "py"
    fake_bin.mkdir()
    py_exe = fake_bin / "python.exe"
    pyw_exe = fake_bin / "pythonw.exe"
    py_exe.write_bytes(b"")
    pyw_exe.write_bytes(b"")
    cmd = build_startup_command(python_exe=py_exe, port=8765)
    assert "pythonw.exe" in cmd and "tray --port 8765 --no-browser" in cmd

    # Portable bundle now includes silent tray launcher VBS
    bundle = build_portable_bundle(tmp_path / "bundle")
    vbs = bundle.output_dir / "Launch in System Tray.vbs"
    assert vbs.is_file()
    assert "achievement_tracker tray" in vbs.read_text(encoding="utf-8")


def _make_fake_gog_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE GamePieceTypes (id INTEGER PRIMARY KEY, type TEXT NOT NULL);
            CREATE TABLE GamePieces (id INTEGER PRIMARY KEY, releaseKey TEXT NOT NULL, gamePieceTypeId INTEGER NOT NULL, value TEXT NOT NULL);
            INSERT INTO GamePieceTypes VALUES (1, 'title'), (2, 'achievements');
            """
        )
        conn.execute(
            "INSERT INTO GamePieces (releaseKey, gamePieceTypeId, value) VALUES (?, 1, ?)",
            ("gog_1207658924", json.dumps({"title": "The Witcher 3: Wild Hunt"})),
        )
        conn.execute(
            "INSERT INTO GamePieces (releaseKey, gamePieceTypeId, value) VALUES (?, 2, ?)",
            (
                "gog_1207658924",
                json.dumps(
                    {
                        "achievements": [
                            {
                                "achievement_key": "GOG_LILAC",
                                "name": "Lilac and Gooseberries",
                                "description": "Find Yennefer of Vengerberg.",
                                "date_unlocked": "2025-05-01T14:20:00Z",
                                "visible": True,
                            },
                            {
                                "achievement_key": "GOG_SECRET",
                                "name": "Hidden Path",
                                "description": "Secret ending.",
                                "date_unlocked": None,
                                "visible": False,
                            },
                        ]
                    }
                ),
            ),
        )
        # Non-GOG entry inside Galaxy must be ignored
        conn.execute(
            "INSERT INTO GamePieces (releaseKey, gamePieceTypeId, value) VALUES (?, 2, ?)",
            ("steam_292030", json.dumps({"achievements": [{"key": "X", "name": "X", "unlocked": True}]})),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def test_gog_local_readonly_import_cli_and_api(tmp_path: Path, capsys) -> None:
    gog_db = _make_fake_gog_db(tmp_path / "galaxy-2.0.db")
    catalogs = read_gog_local_achievements(gog_db)
    assert len(catalogs) == 1
    assert catalogs[0].title == "The Witcher 3: Wild Hunt"
    assert catalogs[0].product_id == "1207658924"
    assert len(catalogs[0].achievements) == 2
    assert catalogs[0].achievements[0].achieved is True
    assert catalogs[0].achievements[1].is_hidden is True

    db_path = tmp_path / "tracker.db"
    assert cli.main(["--db", str(db_path), "import-gog-local", "--gog-db", str(gog_db)]) == 0
    out = capsys.readouterr().out
    assert "1 game(s) (1 new)" in out and "1 newly unlocked" in out

    # Re-importing via CSRF-protected API is idempotent
    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/csrf", headers={"Host": f"127.0.0.1:{port}"})
        csrf = json.loads(c.getresponse().read())["csrf_token"]
        body = json.dumps({"gog_db": str(gog_db)}).encode()
        c.request(
            "POST",
            "/api/actions/import-gog-local",
            body=body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(body)),
            },
        )
        resp = c.getresponse()
        assert resp.status == 200
        payload = json.loads(resp.read())
        assert payload["ok"] is True
        assert payload["newly_unlocked"] == 0
        assert payload["already_unlocked"] == 1
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_tray_auto_reload_fingerprint_and_restart_api(tmp_path: Path) -> None:
    from achievement_tracker.tray import build_restart_tray_args, compute_package_fingerprint

    # Fingerprint changes when a .py file changes
    pkg = tmp_path / "fakepkg"
    (pkg / "ui").mkdir(parents=True)
    py_file = pkg / "mod.py"
    ui_file = pkg / "ui" / "app.js"
    py_file.write_text("x = 1\n", encoding="utf-8")
    ui_file.write_text("console.log(1);\n", encoding="utf-8")

    fp_code_1 = compute_package_fingerprint(pkg, include_ui=False)
    fp_ui_1 = compute_package_fingerprint(pkg, include_ui=True)
    ui_file.write_text("console.log(222);\n", encoding="utf-8")
    assert compute_package_fingerprint(pkg, include_ui=False) == fp_code_1
    assert compute_package_fingerprint(pkg, include_ui=True) != fp_ui_1

    py_file.write_text("x = 9999\n", encoding="utf-8")
    assert compute_package_fingerprint(pkg, include_ui=False) != fp_code_1

    # Restart argv always sets --no-browser and --wait-port cleanly
    rargs = build_restart_tray_args(port=8799, with_connector=True, connector_port=8800)
    assert "--no-browser" in rargs and "--wait-port" in rargs
    assert "--with-connector" in rargs and "8799" in rargs

    # Server exposes build_id and CSRF-protected /api/actions/restart-app
    db_path = tmp_path / "tracker.db"
    open_database(db_path).close()
    srv = make_server(db_path, port=0)
    restarted = threading.Event()
    srv.on_restart_requested = restarted.set
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        c = HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/v1/health", headers={"Host": f"127.0.0.1:{port}"})
        h = json.loads(c.getresponse().read())
        assert isinstance(h.get("build_id"), str) and ":" in h["build_id"]

        c.request("GET", "/api/startup-status", headers={"Host": f"127.0.0.1:{port}"})
        st = json.loads(c.getresponse().read())
        assert st["restart_supported"] is True

        c.request("GET", "/api/csrf", headers={"Host": f"127.0.0.1:{port}"})
        csrf = json.loads(c.getresponse().read())["csrf_token"]
        body = b"{}"
        c.request(
            "POST",
            "/api/actions/restart-app",
            body=body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-CSRF-Token": csrf,
                "Content-Length": str(len(body)),
            },
        )
        resp = c.getresponse()
        assert resp.status == 200
        assert json.loads(resp.read())["restarting"] is True
        assert restarted.wait(timeout=2.0)
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)
