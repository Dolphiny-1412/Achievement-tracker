from __future__ import annotations

import hashlib
import http.client
import json
import threading
import zipfile
from pathlib import Path

import pytest

from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.portable import PortableBuildError, build_portable_bundle
from achievement_tracker.registry import add_game, set_external_id
from achievement_tracker.server import make_server
from achievement_tracker.unlocks import record_imported_achievements


def _req(srv, method: str, path: str, *, host: str | None = None):
    port = srv.server_address[1]
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.putrequest(method, path, skip_host=True)
        client.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        client.endheaders()
        resp = client.getresponse()
        return resp.status, resp.read()
    finally:
        client.close()


def test_v1_integration_api_health_games_lookup_and_achievements(conn, db_path: Path, clock) -> None:
    g1 = add_game(conn, "Phantom Blade Zero", clock=clock)
    g2 = add_game(conn, "Zenless Zone Zero", clock=clock)
    set_external_id(conn, g1, "steam", "4115450", clock=clock)
    set_external_id(conn, g2, "psn", "NPWR41929_00", clock=clock)

    record_imported_achievements(
        conn,
        game_id=g1,
        items=[
            ImportedAchievement(key="a1", title="First Blade", description="Start.", achieved=True, platform="steam"),
            ImportedAchievement(key="a2", title="Master Blade", description="Finish.", achieved=False, platform="steam"),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
        clock=clock,
    )

    srv = make_server(db_path, port=0, clock=clock)
    srv.connector_port = 8766
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        # Health endpoint exposes mode + connector_port (never a secret token)
        st, body = _req(srv, "GET", "/api/v1/health")
        assert st == 200
        health = json.loads(body)
        assert health["status"] == "ok"
        assert health["api_version"] == 1
        assert health["connector_port"] == 8766
        assert "token" not in health

        # Security: foreign Host rejected & POST rejected on v1 read-only endpoints
        st_host, _ = _req(srv, "GET", "/api/v1/health", host="evil.example")
        assert st_host == 403
        st_post, _ = _req(srv, "POST", "/api/v1/games")
        assert st_post == 405

        # External ID lookup (Playnite / Heroic bridge pattern)
        st, body = _req(srv, "GET", "/api/v1/games?platform=steam&external_id=4115450")
        assert st == 200
        games = json.loads(body)["games"]
        assert len(games) == 1
        assert games[0]["id"] == g1
        assert games[0]["external_ids"] == {"steam": "4115450"}
        assert games[0]["unlock_count"] == 1
        assert games[0]["achievement_total"] == 2
        assert games[0]["completion_percent"] == 50.0

        # Name lookup
        st, body = _req(srv, "GET", "/api/v1/games?name=zenless")
        assert st == 200
        assert [g["name"] for g in json.loads(body)["games"]] == ["Zenless Zone Zero"]

        # Per-game achievements endpoint + 404 on unknown id
        st, body = _req(srv, "GET", f"/api/v1/games/{g1}/achievements")
        assert st == 200
        ach = json.loads(body)
        assert ach["game"]["name"] == "Phantom Blade Zero"
        assert len(ach["achievements"]) == 2
        assert {a["source"] for a in ach["achievements"]} == {"platform_import"}

        st_missing, _ = _req(srv, "GET", "/api/v1/games/999999/achievements")
        assert st_missing == 404
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def test_standalone_zip_creation_and_embed_sha256_verification(tmp_path: Path) -> None:
    embed_zip = tmp_path / "python-3.13.5-embed-amd64.zip"
    with zipfile.ZipFile(embed_zip, "w") as zf:
        zf.writestr("python.exe", b"MZ")
        zf.writestr("python313._pth", "python313.zip\r\n.\r\n")
    good_sha = hashlib.sha256(embed_zip.read_bytes()).hexdigest()

    # Wrong SHA-256 is refused
    with pytest.raises(PortableBuildError, match="SHA-256 mismatch"):
        build_portable_bundle(
            tmp_path / "BadSha",
            python_embed_zip=embed_zip,
            python_embed_sha256="0" * 64,
        )

    # Correct SHA-256 + --zip creates archive and matching .sha256 file
    out_dir = tmp_path / "AchievementTracker-Portable-win64"
    summary = build_portable_bundle(
        out_dir,
        python_embed_zip=embed_zip,
        python_embed_sha256=good_sha,
        make_zip=True,
    )
    assert summary.zip_path is not None and summary.zip_path.is_file()
    assert summary.zip_sha256 == hashlib.sha256(summary.zip_path.read_bytes()).hexdigest()
    sha_file = summary.zip_path.with_name(f"{summary.zip_path.name}.sha256")
    assert sha_file.is_file()
    assert summary.zip_sha256 in sha_file.read_text(encoding="utf-8")

    with zipfile.ZipFile(summary.zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "AchievementTracker-Portable-win64/portable.flag" in names
        assert "AchievementTracker-Portable-win64/Launch Achievement Tracker.bat" in names
        assert "AchievementTracker-Portable-win64/runtime/python.exe" in names


def test_launcher_integration_templates_exist_and_stay_loopback_only() -> None:
    repo = Path(__file__).resolve().parents[1]
    playnite_yaml = repo / "integrations" / "playnite" / "extension.yaml"
    playnite_ps = repo / "integrations" / "playnite" / "AchievementTrackerBridge.psm1"
    heroic_bat = repo / "integrations" / "heroic" / "after_game_hook.bat"
    assert playnite_yaml.is_file()
    assert playnite_ps.is_file()
    assert heroic_bat.is_file()
    ps_text = playnite_ps.read_text(encoding="utf-8")
    assert "http://127.0.0.1:8765" in ps_text
    assert "/api/v1/games" in ps_text
