from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from achievement_tracker.processes import FakeProcessProvider, ProcessInfo
from achievement_tracker.registry import add_executable, add_game
from achievement_tracker.server import UI_DIR, make_server
from achievement_tracker.sessions import SessionTracker


@pytest.fixture
def server(conn, db_path: Path, clock):
    srv = make_server(db_path, port=0, clock=clock)  # port 0: pick a free port
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def request(srv, method: str = "GET", path: str = "/", host: str | None = None):
    port = srv.server_address[1]
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.putrequest(method, path, skip_host=True)
        client.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        client.endheaders()
        resp = client.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        client.close()


def test_index_served_with_strict_csp(server) -> None:
    status, headers, body = request(server)
    assert status == 200
    assert b"Achievement Tracker" in body
    csp = headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_localhost_host_header_accepted(server) -> None:
    status, _, _ = request(server, host=f"localhost:{server.server_address[1]}")
    assert status == 200


@pytest.mark.parametrize("host", ["evil.example:8765", "", "127.0.0.1", "127.0.0.1:1"])
def test_foreign_host_header_rejected(server, host: str) -> None:
    status, _, _ = request(server, host=host)
    assert status == 403


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_state_changing_methods_rejected(server, method: str) -> None:
    status, headers, _ = request(server, method=method, path="/api/summary")
    assert status == 405
    assert headers["Allow"] == "GET"


def test_unknown_path_404_and_no_traversal(server) -> None:
    assert request(server, path="/nope")[0] == 404
    assert request(server, path="/../pyproject.toml")[0] == 404
    assert request(server, path="/ui/../server.py")[0] == 404


def test_refuses_non_loopback_bind(db_path: Path) -> None:
    with pytest.raises(ValueError):
        make_server(db_path, host="0.0.0.0", port=0)


def test_summary_shows_playing_now(server, conn, clock) -> None:
    game = add_game(conn, "Lethal Company", clock=clock)
    add_executable(conn, game, process_name="Lethal Company.exe", clock=clock)
    provider = FakeProcessProvider([ProcessInfo(1, "Lethal Company.exe", None, 1.0)])
    tracker = SessionTracker(conn, provider, clock=clock)
    tracker.poll()
    clock.advance(120)
    tracker.poll()

    status, headers, body = request(server, path="/api/summary")
    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    data = json.loads(body)
    assert data["playing_now"][0]["name"] == "Lethal Company"
    assert data["games"][0]["playtime_seconds"] == pytest.approx(120)
    assert data["total_playtime_seconds"] == pytest.approx(120)


def test_stale_open_session_not_shown_as_playing(server, conn, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, process_name="g.exe", clock=clock)
    SessionTracker(conn, FakeProcessProvider([ProcessInfo(1, "g.exe", None, 1.0)]), clock=clock).poll()
    clock.advance(3600)  # monitor stopped an hour ago
    data = json.loads(request(server, path="/api/summary")[2])
    assert data["playing_now"] == []
    assert data["games"][0]["open_session_stale"] is True


def test_sessions_endpoint_and_param_validation(server, conn, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, process_name="g.exe", clock=clock)
    provider = FakeProcessProvider([ProcessInfo(1, "g.exe", None, 1.0)])
    tracker = SessionTracker(conn, provider, clock=clock, end_grace_seconds=0)
    tracker.poll()
    clock.advance(60)
    tracker.poll()
    provider.processes = []
    clock.advance(1)
    tracker.poll()

    status, _, body = request(server, path="/api/sessions?days=14")
    assert status == 200
    sessions = json.loads(body)["sessions"]
    assert sessions[0]["end_reason"] == "process_exit"
    assert sessions[0]["duration_seconds"] == pytest.approx(60)
    assert request(server, path="/api/sessions?days=abc")[0] == 400
    assert request(server, path="/api/sessions?days=0")[0] == 400


def test_ui_makes_no_external_requests() -> None:
    for path in UI_DIR.iterdir():
        text = path.read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text, path.name
        assert "innerHTML" not in text, path.name


def test_index_has_no_inline_script_or_style() -> None:
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    assert "<script>" not in html
    assert "style=" not in html


def post_json(
    srv,
    path: str,
    payload: dict | bytes = None,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
    content_type: str = "application/json",
):
    port = srv.server_address[1]
    body = payload if isinstance(payload, bytes) else json.dumps(payload if payload is not None else {}).encode("utf-8")
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.putrequest("POST", path, skip_host=True)
        client.putheader("Host", f"127.0.0.1:{port}")
        client.putheader("Content-Type", content_type)
        client.putheader("Content-Length", str(len(body)))
        if token is not None:
            client.putheader("X-CSRF-Token", token)
        for k, v in (headers or {}).items():
            client.putheader(k, v)
        client.endheaders(body)
        resp = client.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        client.close()


def test_achievements_endpoint_shows_unlocks_and_progress(server, conn, clock) -> None:
    gid = add_game(conn, "Zenless Zone Zero", clock=clock)
    add_executable(conn, gid, process_name="ZenlessZoneZero.exe", clock=clock)
    provider = FakeProcessProvider([ProcessInfo(1, "ZenlessZoneZero.exe", None, 1.0)])
    tracker = SessionTracker(conn, provider, clock=clock)
    tracker.poll()
    clock.advance(900)  # 15m -> 25% of 1h rule
    tracker.poll()

    # Evaluate via CSRF-authenticated POST action
    csrf = json.loads(request(server, path="/api/csrf")[2])["csrf_token"]
    st, _, eval_body = post_json(server, "/api/actions/evaluate", {}, token=csrf)
    assert st == 200
    assert json.loads(eval_body)["unlocked_count"] == 2

    status, _, body = request(server, path="/api/achievements")
    assert status == 200
    data = json.loads(body)
    assert data["counts_by_source"] == {"tracker_auto": 2}
    h1 = next(p for p in data["progress"] if p["key"] == "playtime_1h" and p["game_id"] == gid)
    assert h1["current"] == pytest.approx(900)
    assert h1["target"] == pytest.approx(3600)
    assert h1["fraction"] == pytest.approx(0.25)
    assert h1["unlocked"] is False


def test_action_endpoints_require_valid_csrf_origin_and_json(server) -> None:
    csrf = json.loads(request(server, path="/api/csrf")[2])["csrf_token"]
    payload = {"name": "New Game", "process_name": "new.exe"}

    # GET on action route -> 405 Allow: POST
    st, hdrs, _ = request(server, method="GET", path="/api/actions/add-game")
    assert st == 405 and hdrs["Allow"] == "POST"

    # Missing or wrong CSRF token -> 403
    assert post_json(server, "/api/actions/add-game", payload, token=None)[0] == 403
    assert post_json(server, "/api/actions/add-game", payload, token="wrong")[0] == 403

    # Foreign Origin / Sec-Fetch-Site -> 403
    assert (
        post_json(
            server,
            "/api/actions/add-game",
            payload,
            token=csrf,
            headers={"Origin": "https://evil.example"},
        )[0]
        == 403
    )
    assert (
        post_json(
            server,
            "/api/actions/add-game",
            payload,
            token=csrf,
            headers={"Sec-Fetch-Site": "cross-site"},
        )[0]
        == 403
    )

    # Non-JSON Content-Type -> 415
    assert (
        post_json(
            server,
            "/api/actions/add-game",
            payload,
            token=csrf,
            content_type="application/x-www-form-urlencoded",
        )[0]
        == 415
    )

    # Oversized body -> 413
    assert post_json(server, "/api/actions/add-game", b"{" + b"a" * 20000 + b"}", token=csrf)[0] == 413


def test_authenticated_add_rename_manual_achievement_and_backup(server, db_path: Path) -> None:
    csrf = json.loads(request(server, path="/api/csrf")[2])["csrf_token"]
    port = server.server_address[1]
    same_origin = {"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"}

    # Add game
    st, _, body = post_json(
        server,
        "/api/actions/add-game",
        {"name": "Balatro", "process_name": "Balatro.exe", "alias": "Bala"},
        token=csrf,
        headers=same_origin,
    )
    assert st == 201
    gid = json.loads(body)["game_id"]

    # Rename game
    st, _, body = post_json(
        server,
        "/api/actions/rename-game",
        {"game_id": gid, "new_name": "Balatro (PC)"},
        token=csrf,
        headers=same_origin,
    )
    assert st == 200
    assert json.loads(body)["name"] == "Balatro (PC)"

    # Record manual achievement (and confirm idempotency on repeat)
    st1, _, body1 = post_json(
        server,
        "/api/actions/manual-achievement",
        {"game_id": gid, "title": "Won Gold Stake", "description": "Cleared Ante 8"},
        token=csrf,
        headers=same_origin,
    )
    assert st1 == 201
    d1 = json.loads(body1)
    assert d1["created"] is True
    assert d1["source"] == "tracker_manual"
    assert d1["verification_level"] == "self_reported"

    st2, _, body2 = post_json(
        server,
        "/api/actions/manual-achievement",
        {"game_id": gid, "title": "Won Gold Stake"},
        token=csrf,
        headers=same_origin,
    )
    assert st2 == 200 and json.loads(body2)["created"] is False

    # Create live backup via action endpoint
    st3, _, body3 = post_json(server, "/api/actions/backup", {}, token=csrf, headers=same_origin)
    assert st3 == 200
    bkp = json.loads(body3)
    assert bkp["ok"] is True and bkp["size_bytes"] > 0
    assert (db_path.parent / "backups" / bkp["filename"]).is_file()


def test_running_suggestions_dedups_multi_process_and_track_adds_exclusions(
    conn, db_path: Path, clock, tmp_path: Path
) -> None:
    games_root = tmp_path / "Games"
    provider = FakeProcessProvider(
        [
            ProcessInfo(101, "PBZ.exe", str(games_root / "Phantom Blade Zero" / "steam" / "PBZ.exe"), 1.0),
            ProcessInfo(102, "PBZ.exe", str(games_root / "Phantom Blade Zero" / "platform" / "PBZ.exe"), 2.0),
            ProcessInfo(103, "crashpad_handler.exe", str(games_root / "Phantom Blade Zero" / "crashpad_handler.exe"), 3.0),
        ]
    )
    srv = make_server(db_path, port=0, clock=clock, provider_factory=lambda: provider)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        from urllib.parse import quote

        st, _, body = request(srv, path=f"/api/running-suggestions?folder={quote(str(games_root))}")
        assert st == 200
        sugg = json.loads(body)["suggestions"]
        # Both PBZ.exe processes collapse into 1 clean suggestion; crashpad_handler is ignored
        assert len(sugg) == 1
        assert sugg[0]["suggested_title"] == "Phantom Blade Zero"

        # POST on GET-only running-suggestions -> 405
        assert request(srv, method="POST", path="/api/running-suggestions")[0] == 405

        # Track it via CSRF action with with_helper_exclusions=True
        csrf = json.loads(request(srv, path="/api/csrf")[2])["csrf_token"]
        st_add, _, _ = post_json(
            srv,
            "/api/actions/add-game",
            {
                "name": sugg[0]["suggested_title"],
                "install_dir": sugg[0]["install_dir"],
                "with_helper_exclusions": True,
            },
            token=csrf,
        )
        assert st_add == 201

        # Now running-suggestions returns empty because Phantom Blade Zero is tracked!
        st2, _, body2 = request(srv, path=f"/api/running-suggestions?folder={quote(str(games_root))}")
        assert st2 == 200
        assert json.loads(body2)["suggestions"] == []

        # Helper exclusions were attached automatically
        excluded_count = conn.execute(
            "SELECT count(*) FROM game_executables WHERE excluded = 1"
        ).fetchone()[0]
        assert excluded_count >= 5
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_large_library_summary_and_paginated_achievement_search(conn, server, clock) -> None:
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import set_external_id
    from achievement_tracker.unlocks import record_imported_achievements

    gid = add_game(conn, "Elden Ring", clock=clock)
    set_external_id(conn, gid, "psn", "NPWR12345_00", clock=clock)
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement(
                key="psn_plat",
                title="Elden Lord",
                description="Obtained all trophies",
                achieved=True,
                platform="psn",
                grade="platinum",
            ),
            ImportedAchievement(
                key="psn_gold",
                title="Dragonlord Placidusax",
                description="Defeated Dragonlord Placidusax",
                achieved=True,
                platform="psn",
                grade="gold",
            ),
            ImportedAchievement(
                key="psn_locked",
                title="Dragon Slayer",
                description="Defeat another dragon",
                achieved=False,
                platform="psn",
                grade="bronze",
            ),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="psn",
        clock=clock,
    )

    st, _, body = request(server, "GET", "/api/summary")
    assert st == 200
    summary = json.loads(body)
    assert summary["total_unlocks"] == 2
    assert summary["total_definitions"] == 3
    assert summary["trophy_grades"] == {"platinum": 1, "gold": 1, "silver": 0, "bronze": 0}
    assert summary["games"][0]["achievement_total"] == 3
    assert summary["games"][0]["trophy_grades"] == {"platinum": 1, "gold": 1, "silver": 0, "bronze": 0}
    assert summary["games"][0]["platforms"] == ["psn"]
    assert len(summary["recent_unlocks"]) == 2

    # Sort modes on /api/achievements (grade, title, locked, invalid -> 400)
    st, _, body = request(server, "GET", "/api/achievements?sort=grade")
    assert st == 200
    assert [c["grade"] for c in json.loads(body)["catalog"]] == ["platinum", "gold", "bronze"]

    st, _, body = request(server, "GET", "/api/achievements?sort=locked")
    assert st == 200
    assert json.loads(body)["catalog"][0]["unlocked"] is False

    st, _, body = request(server, "GET", "/api/achievements?sort=title")
    assert st == 200
    assert [c["title"] for c in json.loads(body)["catalog"]] == [
        "Dragon Slayer",
        "Dragonlord Placidusax",
        "Elden Lord",
    ]

    assert request(server, "GET", "/api/achievements?sort=bogus")[0] == 400

    # Search + pagination + platform filter
    st, _, body = request(server, "GET", "/api/achievements?platform=psn&q=dragon&limit=1&offset=0")
    assert st == 200
    page1 = json.loads(body)
    assert page1["catalog_total"] == 2
    assert page1["has_more"] is True
    assert len(page1["catalog"]) == 1
    assert page1["catalog"][0]["unlocked"] is True
    assert page1["catalog"][0]["title"] == "Dragonlord Placidusax"

    st, _, body = request(server, "GET", "/api/achievements?platform=psn&q=dragon&limit=1&offset=1")
    assert st == 200
    page2 = json.loads(body)
    assert page2["has_more"] is False
    assert len(page2["catalog"]) == 1
    assert page2["catalog"][0]["unlocked"] is False


def test_manage_scan_plugins_and_offline_steam_actions(
    server, tmp_path: Path, monkeypatch
) -> None:
    csrf = json.loads(request(server, path="/api/csrf")[2])["csrf_token"]

    # 1. Plugins status reports disabled-by-default and never leaks secret values
    monkeypatch.setenv("STEAM_API_KEY", "super-secret-value-never-expose")
    st, _, body = request(server, path="/api/plugins-status")
    assert st == 200
    assert b"super-secret-value-never-expose" not in body
    plugins = {p["id"]: p for p in json.loads(body)["plugins"]}
    assert plugins["steam"]["enabled"] is False
    assert plugins["steam"]["secret_configured"] is True

    # Toggle plugin via CSRF-authenticated POST
    assert post_json(server, "/api/actions/toggle-plugin", {"plugin_id": "steam", "enabled": True}, token=None)[0] == 403
    st, _, _ = post_json(server, "/api/actions/toggle-plugin", {"plugin_id": "steam", "enabled": True}, token=csrf)
    assert st == 200
    plugins_after = {p["id"]: p for p in json.loads(request(server, path="/api/plugins-status")[2])["plugins"]}
    assert plugins_after["steam"]["enabled"] is True

    # 2. Scan custom folder preview + register
    games_dir = tmp_path / "MyGames"
    exe = games_dir / "Cool Indie" / "CoolIndie.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ" + b"\x00" * 32)

    st, _, prev_body = post_json(
        server,
        "/api/actions/scan-library",
        {"steam": False, "epic": False, "folder": str(games_dir), "add": False},
        token=csrf,
    )
    assert st == 200
    prev = json.loads(prev_body)
    assert prev["found"] == 1 and prev["added"] == 0

    st, _, add_body = post_json(
        server,
        "/api/actions/scan-library",
        {"steam": False, "epic": False, "folder": str(games_dir), "add": True},
        token=csrf,
    )
    assert st == 200
    added = json.loads(add_body)
    assert added["found"] == 1 and added["added"] == 1

    # 3. Offline Steam sync & icon sync endpoints work cleanly with empty Steam links
    st, _, ls_body = post_json(server, "/api/actions/import-steam-local", {}, token=csrf)
    assert st == 200 and json.loads(ls_body)["ok"] is True

    st, _, ic_body = post_json(server, "/api/actions/sync-icons", {"limit": 50}, token=csrf)
    assert st == 200 and json.loads(ic_body)["downloaded"] == 0


def test_match_steam_catalog_uncapped_and_single_game_manual_appid(
    server: DashboardServer,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from achievement_tracker import server as server_mod
    from achievement_tracker.db import open_database
    from achievement_tracker.adapters.steam import CatalogEnrichSummary
    from achievement_tracker.db import open_database
    from achievement_tracker.registry import list_external_ids, set_game_category

    conn = open_database(db_path)
    try:
        game_ids = [add_game(conn, f"Test Game {i:02d}") for i in range(35)]
        app_id = add_game(conn, "Desktop Mate")
        set_game_category(conn, app_id, "app")
    finally:
        conn.close()

    seen_calls: list[list[int]] = []

    def fake_enrich(conn, target_ids, **_kwargs):
        seen_calls.append(list(target_ids))
        return CatalogEnrichSummary(
            checked=len(target_ids),
            matched_appids=1,
            schemas_synced=1,
            definitions_imported=12,
            unmatched=max(0, len(target_ids) - 1),
        )

    monkeypatch.setattr(server_mod, "auto_enrich_game_catalogs", fake_enrich)
    csrf = json.loads(request(server, path="/api/csrf")[2])["csrf_token"]

    # 1. Uncapped library match checks ALL real games (past the old 30-game cap) and excludes apps
    st, _, body = post_json(server, "/api/actions/match-steam-catalog", {}, token=csrf)
    assert st == 200
    payload = json.loads(body)
    assert payload["ok"] is True
    assert len(seen_calls) == 1
    assert app_id not in seen_calls[0]
    for gid in game_ids:
        assert gid in seen_calls[0]

    # 2. Single-game match with explicit steam_app_id links the ID, targets only that game, and exercises cache_icons
    target_gid = game_ids[0]
    st, _, body2 = post_json(
        server,
        "/api/actions/match-steam-catalog",
        {"game_id": target_gid, "steam_app_id": "4150720", "cache_icons": True},
        token=csrf,
    )
    assert st == 200
    assert json.loads(body2)["icons_downloaded"] == 0
    assert seen_calls[1] == [target_gid]

    conn = open_database(db_path)
    try:
        links = list_external_ids(conn, game_id=target_gid)
        assert ("steam", "4150720") in [(e.platform, e.external_id) for e in links]
    finally:
        conn.close()


def test_psn_lookup_config_and_auto_fetch_psn_catalog_endpoint(
    server: DashboardServer,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from achievement_tracker import server as server_mod
    from achievement_tracker.db import open_database

    csrf = json.loads(request(server, path="/api/csrf")[2])["csrf_token"]

    st, _, body = request(server, path="/api/psn-lookup-config")
    assert st == 200 and json.loads(body)["lookup_handles"] == []

    st, _, body = post_json(
        server,
        "/api/actions/set-psn-lookup-handles",
        {"handles": "Optinooby, PowerPyx"},
        token=csrf,
    )
    assert st == 200
    assert json.loads(body)["lookup_handles"] == ["Optinooby", "PowerPyx"]

    st_bad, _, _ = post_json(
        server,
        "/api/actions/set-psn-lookup-handles",
        {"handles": "bad handle!"},
        token=csrf,
    )
    assert st_bad == 400

    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Phantom Blade Zero")
    finally:
        conn.close()

    monkeypatch.setattr(
        server_mod,
        "auto_sync_psn_catalog_for_game",
        lambda *_a, **_kw: ("NPWR62534_00", "trophy2", 36),
    )
    st, _, body = post_json(
        server,
        "/api/actions/fetch-psn-catalog",
        {"game_id": gid, "cache_icons": False},
        token=csrf,
    )
    assert st == 200
    payload = json.loads(body)
    assert payload["ok"] is True
    assert payload["matched"] is True
    assert payload["np_communication_id"] == "NPWR62534_00"
    assert payload["definitions_imported"] == 36


def test_achievements_grade_and_hidden_filters(
    server: DashboardServer,
    db_path: Path,
) -> None:
    from achievement_tracker.db import open_database
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.unlocks import record_imported_achievements

    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Filter Test Game")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("p0", "Master Plat", "All trophies", False, platform="psn", grade="platinum", is_hidden=False),
                ImportedAchievement("p1", "Secret Gold", "Hidden boss", False, platform="psn", grade="gold", is_hidden=True),
                ImportedAchievement("p2", "Visible Bronze", "Start game", True, platform="psn", grade="bronze", is_hidden=False),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
    finally:
        conn.close()

    st, _, body = request(server, path=f"/api/achievements?game_id={gid}&grade=platinum")
    assert st == 200
    items = json.loads(body)["catalog"]
    assert [i["title"] for i in items] == ["Master Plat"]

    st, _, body = request(server, path=f"/api/achievements?game_id={gid}&hidden=hidden")
    assert st == 200
    items = json.loads(body)["catalog"]
    assert [i["title"] for i in items] == ["Secret Gold"]

    st, _, body = request(server, path=f"/api/achievements?game_id={gid}&hidden=visible")
    assert st == 200
    items = json.loads(body)["catalog"]
    assert {i["title"] for i in items} == {"Master Plat", "Visible Bronze"}

    st_bad1, _, _ = request(server, path=f"/api/achievements?game_id={gid}&grade=diamond")
    assert st_bad1 == 400
    st_bad2, _, _ = request(server, path=f"/api/achievements?game_id={gid}&hidden=maybe")
    assert st_bad2 == 400


def test_custom_game_icon_startup_and_bulk_psn_match_endpoints(
    server: DashboardServer,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    from achievement_tracker import server as server_mod
    from achievement_tracker.adapters.psn import PsnCatalogMatchSummary
    from achievement_tracker.db import open_database

    csrf = json.loads(request(server, path="/api/csrf")[2])["csrf_token"]

    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Custom Cover Title")
    finally:
        conn.close()

    # 1. Set custom cover icon (PNG accepted, SVG rejected)
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    data_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
    st, _, body = post_json(
        server,
        "/api/actions/set-game-icon",
        {"game_id": gid, "data_base64": data_uri},
        token=csrf,
    )
    assert st == 200
    assert json.loads(body)["icon"].startswith("/api/icons/games/")

    svg_uri = "data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode("ascii")
    st_bad, _, _ = post_json(
        server,
        "/api/actions/set-game-icon",
        {"game_id": gid, "data_base64": svg_uri},
        token=csrf,
    )
    assert st_bad == 400

    # 2. Startup status & toggle (monkeypatched so Windows Registry is untouched)
    startup_state = {"cmd": None}

    def fake_get_startup():
        return startup_state["cmd"]

    def fake_set_startup(enabled: bool):
        startup_state["cmd"] = '"pythonw.exe" -m achievement_tracker tray' if enabled else None
        return startup_state["cmd"]

    monkeypatch.setattr(server_mod, "get_windows_startup", fake_get_startup)
    monkeypatch.setattr(server_mod, "set_windows_startup", fake_set_startup)

    st, _, body = request(server, path="/api/startup-status")
    assert st == 200 and json.loads(body)["enabled"] is False

    st, _, body = post_json(server, "/api/actions/set-startup", {"enabled": True}, token=csrf)
    assert st == 200 and json.loads(body)["enabled"] is True

    st, _, body = request(server, path="/api/startup-status")
    assert st == 200 and json.loads(body)["enabled"] is True

    # 3. Bulk auto-match PSN catalog endpoint
    monkeypatch.setattr(
        server_mod,
        "auto_match_psn_catalogs",
        lambda *_a, **_kw: PsnCatalogMatchSummary(checked=3, matched=2, definitions_imported=80, unmatched=1),
    )
    st, _, body = post_json(
        server,
        "/api/actions/match-psn-catalog",
        {"played_only": True, "cache_icons": False},
        token=csrf,
    )
    assert st == 200
    payload = json.loads(body)
    assert payload["checked"] == 3 and payload["matched"] == 2 and payload["definitions_imported"] == 80
