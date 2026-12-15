from __future__ import annotations

import http.client
import json
import sqlite3
import threading
from pathlib import Path
from typing import Mapping

import pytest

from achievement_tracker.adapters import AdapterError, HttpResponse
from achievement_tracker.adapters.psn import (
    PsnHttpResponse,
    import_psn_json_file,
    sync_psn_account,
)
from achievement_tracker.adapters.steam import fetch_steam_schema_only
from achievement_tracker.cli import main as cli_main
from achievement_tracker.icons import (
    MAX_ICON_BYTES,
    cache_icons_for_database,
    detect_image_ext,
    download_icon,
)
from achievement_tracker.plugins import PluginDisabledError, set_plugin_enabled
from achievement_tracker.registry import (
    add_executable,
    add_game,
    find_game,
    find_game_by_external_id,
    list_games,
    list_rules,
)
from achievement_tracker.server import make_server
from achievement_tracker.unlocks import evaluate_database, list_unlocks, record_imported_achievements

# Minimal valid PNG header (12+ bytes)
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
FAKE_JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


class FakeHttpFetcher:
    def __init__(self, responses: dict[str, HttpResponse]) -> None:
        self._responses = responses
        self.calls: list[str] = []

    def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
        self.calls.append(url)
        for key, resp in self._responses.items():
            if key in url:
                return resp
        return HttpResponse(404, b"")


class FakePsnTransport:
    def __init__(self, routes: dict[str, PsnHttpResponse]) -> None:
        self._routes = routes
        self.calls: list[tuple[str, str]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        follow_redirects: bool = True,
        timeout: float = 15.0,
    ) -> PsnHttpResponse:
        self.calls.append((method, url))
        for key, resp in sorted(self._routes.items(), key=lambda kv: -len(kv[0])):
            if key in url:
                return resp
        return PsnHttpResponse(404, {}, b"{}")


# -- Local icon cache & security ----------------------------------------------


def test_icon_download_validates_host_format_and_size(tmp_path: Path) -> None:
    cache = tmp_path / "icons"

    # Disallowed host rejected (including spoofed suffix without leading dot)
    with pytest.raises(AdapterError, match="not allowlisted"):
        download_icon("https://evil.example/a.png", platform="steam", cache_dir=cache)
    with pytest.raises(AdapterError, match="not allowlisted"):
        download_icon("https://evilsteamstatic.com/a.png", platform="steam", cache_dir=cache)

    # Official Steam & PSN CDN subdomains accepted
    cdn_fetcher = FakeHttpFetcher({"steamstatic": HttpResponse(200, FAKE_PNG), "playstation": HttpResponse(200, FAKE_JPG)})
    rel_s, _ = download_icon("https://cdn.akamai.steamstatic.com/a.png", platform="steam", cache_dir=cache, fetcher=cdn_fetcher)
    rel_p, _ = download_icon("https://psn-rsc.prod.dl.playstation.net/b.jpg", platform="psn", cache_dir=cache, fetcher=cdn_fetcher)
    assert rel_s.startswith("steam/") and rel_p.startswith("psn/")

    # Legacy steamcdn-a.akamaihd.net /steamcommunity/public/... maps to shared.*.steamstatic.com/community_assets/...
    # Also verify an HTML 200 on the first candidate falls through to the next candidate cleanly.
    legacy_fetcher = FakeHttpFetcher(
        {
            "shared.fastly.steamstatic.com/community_assets/": HttpResponse(200, b"<!DOCTYPE html><html>"),
            "shared.akamai.steamstatic.com/community_assets/": HttpResponse(200, FAKE_JPG),
        }
    )
    rel_legacy, _ = download_icon(
        "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/4115450/abc.jpg",
        platform="steam",
        cache_dir=cache,
        fetcher=legacy_fetcher,
    )
    assert rel_legacy.endswith(".jpg")
    assert legacy_fetcher.calls[0] == (
        "https://shared.fastly.steamstatic.com/community_assets/images/apps/4115450/abc.jpg"
    )
    assert legacy_fetcher.calls[1] == (
        "https://shared.akamai.steamstatic.com/community_assets/images/apps/4115450/abc.jpg"
    )

    # SVG / HTML rejected even from an allowlisted host (prevents XSS)
    svg_fetcher = FakeHttpFetcher(
        {"steamcdn": HttpResponse(200, b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>")}
    )
    with pytest.raises(AdapterError, match="raster image"):
        download_icon(
            "https://steamcdn-a.akamaihd.net/icon.svg", platform="steam", cache_dir=cache, fetcher=svg_fetcher
        )

    # Oversized file rejected
    big_fetcher = FakeHttpFetcher({"steamcdn": HttpResponse(200, FAKE_PNG + b"0" * (MAX_ICON_BYTES + 10))})
    with pytest.raises(AdapterError, match="exceeds"):
        download_icon(
            "https://steamcdn-a.akamaihd.net/big.png", platform="steam", cache_dir=cache, fetcher=big_fetcher
        )

    # Valid PNG downloads once, then hits cache on second call
    ok_fetcher = FakeHttpFetcher({"steamcdn": HttpResponse(200, FAKE_PNG)})
    rel1, new1 = download_icon(
        "https://steamcdn-a.akamaihd.net/ok.png", platform="steam", cache_dir=cache, fetcher=ok_fetcher
    )
    rel2, new2 = download_icon(
        "https://steamcdn-a.akamaihd.net/ok.png", platform="steam", cache_dir=cache, fetcher=ok_fetcher
    )
    assert rel1 == rel2 and rel1.startswith("steam/") and rel1.endswith(".png")
    assert new1 is True and new2 is False
    assert len(ok_fetcher.calls) == 1
    assert detect_image_ext(FAKE_JPG) == ".jpg"


def test_cache_icons_respects_game_and_platform_filters(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    g1 = add_game(conn, "Game One", clock=clock)
    g2 = add_game(conn, "Game Two", clock=clock)
    conn.execute(
        """
        INSERT INTO achievements (game_id, source, key, title, platform, icon_url, created_at)
        VALUES
            (?, 'platform_import', 's1', 'Steam 1', 'steam', 'https://steamcdn-a.akamaihd.net/s1.png', '2026-01-01T00:00:00.000Z'),
            (?, 'platform_import', 'p1', 'PSN 1', 'psn', 'https://image.api.playstation.com/p1.png', '2026-01-01T00:00:00.000Z')
        """,
        (g1, g2),
    )
    conn.commit()
    fetcher = FakeHttpFetcher(
        {
            "steamcdn": HttpResponse(404, b""),
            "playstation": HttpResponse(200, FAKE_PNG),
        }
    )
    # Caching only game 2 / psn must NOT touch game 1's broken steam icon URL
    res = cache_icons_for_database(conn, cache_dir=tmp_path / "icons", fetcher=fetcher, game_id=g2, platform="psn")
    assert res.downloaded == 1 and res.failed == 0
    assert len(fetcher.calls) == 1


# -- Steam schema-only sync + icon caching + local icon HTTP route ------------


def test_steam_schema_only_caches_icons_and_serves_locally(
    conn: sqlite3.Connection, db_path: Path, tmp_path: Path, clock
) -> None:
    gid = add_game(conn, "Cuphead", clock=clock)
    set_plugin_enabled(tmp_path, "steam", True)
    fetcher = FakeHttpFetcher(
        {
            "GetSchemaForGame": HttpResponse(
                200,
                json.dumps(
                    {
                        "game": {
                            "availableGameStats": {
                                "achievements": [
                                    {
                                        "name": "ACH_1",
                                        "displayName": "Taking Names",
                                        "description": "Defeat a boss.",
                                        "icon": "https://steamcdn-a.akamaihd.net/ach1.png",
                                        "icongray": "https://steamcdn-a.akamaihd.net/ach1_gray.jpg",
                                    }
                                ]
                            }
                        }
                    }
                ).encode("utf-8"),
            ),
            "ach1.png": HttpResponse(200, FAKE_PNG),
            "ach1_gray.jpg": HttpResponse(200, FAKE_JPG),
        }
    )

    items = fetch_steam_schema_only(api_key="k", app_id=268910, data_dir=tmp_path, fetcher=fetcher)
    assert len(items) == 1 and items[0].achieved is False
    record_imported_achievements(
        conn,
        game_id=gid,
        items=items,
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
        clock=clock,
    )

    cache_dir = db_path.parent / "cache" / "icons"
    summary = cache_icons_for_database(conn, cache_dir=cache_dir, fetcher=fetcher)
    assert summary.downloaded == 2 and summary.failed == 0

    # Dashboard serves the locked gray icon locally (never remote URL!)
    srv = make_server(db_path, port=0, clock=clock)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            c.request("GET", "/api/achievements", headers={"Host": f"127.0.0.1:{port}"})
            ach_data = json.loads(c.getresponse().read())
            cat = ach_data["catalog"]
            assert len(cat) == 1
            assert cat[0]["unlocked"] is False
            assert cat[0]["platform"] == "steam"
            icon_route = cat[0]["icon"]
            assert icon_route.startswith("/api/icons/steam/") and icon_route.endswith(".jpg")

            c.request("GET", icon_route, headers={"Host": f"127.0.0.1:{port}"})
            resp = c.getresponse()
            assert resp.status == 200
            assert resp.getheader("Content-Type") == "image/jpeg"
            assert resp.getheader("X-Content-Type-Options") == "nosniff"
            assert resp.read() == FAKE_JPG

            # Path traversal rejected
            c.request("GET", "/api/icons/../../tracker.db", headers={"Host": f"127.0.0.1:{port}"})
            assert c.getresponse().status == 404
        finally:
            c.close()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


# -- PSN read-only adapter: cross-progression + console-only games ------------


def test_psn_disabled_by_default_and_expired_npsso_error(conn: sqlite3.Connection, tmp_path: Path) -> None:
    from achievement_tracker.adapters.psn import _extract_npsso

    assert _extract_npsso('{"npsso":"' + "a" * 64 + '"}') == "a" * 64
    assert _extract_npsso('  "' + "b" * 64 + '"  ') == "b" * 64

    with pytest.raises(PluginDisabledError):
        sync_psn_account(conn, npsso="x" * 64, data_dir=tmp_path)

    set_plugin_enabled(tmp_path, "psn", True)
    bad_transport = FakePsnTransport({"/oauth/authorize": PsnHttpResponse(302, {"location": "https://err"}, b"")})
    with pytest.raises(AdapterError, match="expired or invalid"):
        sync_psn_account(conn, npsso="x" * 64, data_dir=tmp_path, transport=bad_transport)


def test_psn_sync_unifies_cross_progression_zzz_and_creates_console_only_game(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    # Existing PC game (Zenless Zone Zero) with a recorded PC session + Layer 1 unlock
    zzz_id = add_game(conn, "Zenless Zone Zero", clock=clock)
    add_executable(conn, zzz_id, process_name="ZenlessZoneZero.exe", clock=clock)
    conn.execute(
        "INSERT INTO sessions (game_id, started_at, last_seen_at) VALUES (?, '2026-01-01T10:00:00.000Z', '2026-01-01T10:20:00.000Z')",
        (zzz_id,),
    )
    evaluate_database(conn, clock=clock)

    set_plugin_enabled(tmp_path, "psn", True)
    transport = FakePsnTransport(
        {
            "/oauth/authorize": PsnHttpResponse(
                302,
                {"location": "com.scee.psxandroid.scecompcall://redirect?code=v3.TESTCODE"},
                b"",
            ),
            "/oauth/token": PsnHttpResponse(
                200, {}, json.dumps({"access_token": "bearer-test-token"}).encode("utf-8")
            ),
            "/trophyTitles": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "trophyTitles": [
                            {
                                "npCommunicationId": "NPWR32100_00",
                                "trophyTitleName": "Zenless Zone Zero",
                                "trophyTitlePlatform": "PS5",
                                "npServiceName": "trophy2",
                            },
                            {
                                "npCommunicationId": "NPWR40000_00",
                                "trophyTitleName": "Astro Bot",
                                "trophyTitlePlatform": "PS5",
                                "npServiceName": "trophy2",
                            },
                        ]
                    }
                ).encode("utf-8"),
            ),
            "/npCommunicationIds/NPWR32100_00/trophyGroups/all/trophies": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "trophies": [
                            {
                                "trophyId": 0,
                                "trophyName": "Proxy Legend",
                                "trophyDetail": "Earn all trophies.",
                                "trophyType": "platinum",
                                "trophyIconUrl": "https://image.api.playstation.com/zzz_plat.png",
                            },
                            {
                                "trophyId": 1,
                                "trophyName": "Welcome to New Eridu",
                                "trophyDetail": "Finish the prologue.",
                                "trophyType": "bronze",
                                "trophyIconUrl": "https://image.api.playstation.com/zzz_bronze.png",
                            },
                        ]
                    }
                ).encode("utf-8"),
            ),
            "/users/me/npCommunicationIds/NPWR32100_00/trophyGroups/all/trophies": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "trophies": [
                            {"trophyId": 0, "earned": False},
                            {"trophyId": 1, "earned": True, "earnedDateTime": "2026-01-02T14:30:00Z"},
                        ]
                    }
                ).encode("utf-8"),
            ),
            "/npCommunicationIds/NPWR40000_00/trophyGroups/all/trophies": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "trophies": [
                            {
                                "trophyId": 1,
                                "trophyName": "Astro Saved",
                                "trophyDetail": "Rescue first bot.",
                                "trophyType": "gold",
                            }
                        ]
                    }
                ).encode("utf-8"),
            ),
            "/users/me/npCommunicationIds/NPWR40000_00/trophyGroups/all/trophies": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {"trophies": [{"trophyId": 1, "earned": True, "earnedDateTime": "2026-01-03T18:00:00Z"}]}
                ).encode("utf-8"),
            ),
        }
    )

    res1 = sync_psn_account(conn, npsso="n" * 64, data_dir=tmp_path, transport=transport, clock=clock)
    assert res1.games_synced == 2
    assert res1.games_linked_existing == 1  # ZZZ linked to existing PC game!
    assert res1.games_created == 1  # Astro Bot created as console-only!
    assert res1.trophies_seen == 3
    assert res1.newly_unlocked == 2

    # ZZZ unified: keeps PC executable + Layer 1 unlock + PSN bronze trophy!
    assert find_game_by_external_id(conn, "psn", "NPWR32100_00").id == zzz_id
    zzz_unlocks = list_unlocks(conn, game_id=zzz_id)
    assert {(u.source, u.platform, u.grade) for u in zzz_unlocks} == {
        ("tracker_auto", None, None),
        ("platform_import", "psn", "bronze"),
    }

    # Astro Bot exists with 0 PC executable rules and its Gold PSN trophy!
    astro = find_game(conn, "Astro Bot")
    assert astro is not None
    assert list_rules(conn, astro.id) == []
    astro_unlocks = list_unlocks(conn, game_id=astro.id)
    assert len(astro_unlocks) == 1 and astro_unlocks[0].grade == "gold"

    # Second sync is completely idempotent
    res2 = sync_psn_account(conn, npsso="n" * 64, data_dir=tmp_path, transport=transport, clock=clock)
    assert res2.games_created == 0 and res2.newly_unlocked == 0 and res2.already_unlocked == 2


def test_offline_psn_json_import_and_console_cli(db_path: Path, tmp_path: Path, capsys) -> None:
    # Console-only game via CLI
    assert cli_main(["--db", str(db_path), "add-game", "Bloodborne", "--console", "--external-id", "psn:NPWR08266_00"]) == 0
    assert cli_main(["--db", str(db_path), "link-game", "Bloodborne", "psn", "NPWR08266_00"]) == 0

    psn_file = tmp_path / "psn.json"
    psn_file.write_text(
        json.dumps(
            {
                "games": [
                    {
                        "title": "Bloodborne",
                        "np_communication_id": "NPWR08266_00",
                        "platform": "PS4",
                        "trophies": [
                            {
                                "id": "1",
                                "title": "Father Gascoigne",
                                "description": "Defeat the beast that once was Father Gascoigne.",
                                "grade": "bronze",
                                "earned": True,
                                "earned_at": "2026-01-04T20:00:00.000Z",
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["--db", str(db_path), "import-psn", "--from-json", str(psn_file)]) == 0
    out = capsys.readouterr().out
    assert "1 newly unlocked" in out
    assert "1 linked to existing" in out


def test_icon_download_survives_timeout_and_wraps_urllib_timeout(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch, clock
) -> None:
    import urllib.request

    from achievement_tracker.adapters import AdapterError, UrllibFetcher
    from achievement_tracker.icons import cache_icons_for_database
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.unlocks import record_imported_achievements

    # 1. UrllibFetcher wraps raw socket TimeoutError into AdapterError (never leaks uncaught TimeoutError)
    def fake_urlopen(_req, timeout=15.0):
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    fetcher = UrllibFetcher(frozenset(), allowed_suffixes=(".steamstatic.com",))
    with pytest.raises(AdapterError, match="timed out"):
        fetcher.get("https://shared.fastly.steamstatic.com/community_assets/images/apps/1/a.jpg")

    # 2. cache_icons_for_database counts timed-out icons as failed without crashing and still saves good ones
    gid = add_game(conn, "Timeout Test", clock=clock)
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement(
                "BAD",
                "Slow Icon",
                None,
                False,
                platform="steam",
                icon_url="https://shared.fastly.steamstatic.com/community_assets/images/apps/1/slow.jpg",
            ),
            ImportedAchievement(
                "GOOD",
                "Fast Icon",
                None,
                False,
                platform="steam",
                icon_url="https://shared.fastly.steamstatic.com/community_assets/images/apps/1/fast.jpg",
            ),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
        clock=clock,
    )

    class FlakyFetcher:
        def get(self, url: str, *, timeout: float = 15.0):
            if "slow.jpg" in url:
                raise AdapterError("network request failed: The read operation timed out")
            return HttpResponse(status=200, body=b"\xff\xd8\xff\xe0" + b"\x00" * 32)

    progress_ticks = []
    summary = cache_icons_for_database(
        conn,
        cache_dir=tmp_path / "icons",
        fetcher=FlakyFetcher(),
        progress=lambda d, t, dl, al, fl: progress_ticks.append((d, t, dl, al, fl)),
    )
    assert summary.downloaded == 1
    assert summary.failed == 1
    assert "timed out" in (summary.sample_error or "")
    assert progress_ticks[-1] == (2, 2, 1, 0, 1)


def test_sync_psn_catalog_for_game_fetches_global_trophies_and_falls_back_service(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    from achievement_tracker.adapters.psn import sync_psn_catalog_for_game
    from achievement_tracker.dedup import load_deduplicated_achievements
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.unlocks import record_imported_achievements

    gid = add_game(conn, "Sekiro: Shadows Die Twice", clock=clock)
    # Existing PC Steam unlocked achievement
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[ImportedAchievement("S_1", "Man Without Equal", "Defeated all bosses.", True, platform="steam")],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
        clock=clock,
    )

    set_plugin_enabled(tmp_path, "psn", True)
    transport = FakePsnTransport(
        {
            "/oauth/authorize": PsnHttpResponse(
                302,
                {"location": "com.scee.psxandroid.scecompcall://redirect?code=v3.TESTCODE"},
                b"",
            ),
            "/oauth/token": PsnHttpResponse(
                200, {}, json.dumps({"access_token": "bearer-test-token"}).encode("utf-8")
            ),
            # Simulate PS4 game: trophy2 returns 404, auto-fallback to trophy returns 200!
            "npServiceName=trophy2": PsnHttpResponse(404, {}, b'{"error":{"message":"Not found"}}'),
            "npServiceName=trophy": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "trophies": [
                            {
                                "trophyId": 0,
                                "trophyName": "Sekiro",
                                "trophyDetail": "All trophies have been unlocked.",
                                "trophyType": "platinum",
                                "trophyIconUrl": "https://image.api.playstation.com/sekiro_plat.png",
                            },
                            {
                                "trophyId": 1,
                                "trophyName": "Man Without Equal",
                                "trophyDetail": "Defeated all bosses.",
                                "trophyType": "gold",
                                "trophyIconUrl": "https://image.api.playstation.com/sekiro_gold.png",
                            },
                        ]
                    }
                ).encode("utf-8"),
            ),
        }
    )

    np_id, svc, defs_seen = sync_psn_catalog_for_game(
        conn,
        game_id=gid,
        np_communication_id="NPWR-15587_00",
        npsso="n" * 64,
        data_dir=tmp_path,
        transport=transport,
        clock=clock,
    )
    assert np_id == "NPWR15587_00"
    assert svc == "trophy"
    assert defs_seen == 2
    assert find_game_by_external_id(conn, "psn", "NPWR15587_00").id == gid

    # Deduplicated view makes PSN primary (gold grade) while preserving PC Steam unlock!
    ded = {d["title"]: d for d in load_deduplicated_achievements(conn, game_id=gid)}
    assert ded["Man Without Equal"]["platform"] == "psn"
    assert ded["Man Without Equal"]["platforms"] == ["psn", "steam"]
    assert ded["Man Without Equal"]["grade"] == "gold"
    assert ded["Man Without Equal"]["unlocked"] is True
    assert ded["Sekiro"]["grade"] == "platinum"
    assert ded["Sekiro"]["unlocked"] is False


def test_sync_psn_rarity_for_database_backfills_trophy_earned_rate(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    from achievement_tracker.adapters.psn import sync_psn_rarity_for_database
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import set_external_id
    from achievement_tracker.unlocks import record_imported_achievements

    gid = add_game(conn, "Astro Bot", clock=clock)
    set_external_id(conn, gid, "psn", "NPWR40000_00", clock=clock)
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement("psn_NPWR40000_00_0", "Astro Platinum", None, False, platform="psn", grade="platinum"),
            ImportedAchievement("psn_NPWR40000_00_1", "First Bot", None, True, platform="psn", grade="bronze"),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="psn",
        clock=clock,
    )

    set_plugin_enabled(tmp_path, "psn", True)
    transport = FakePsnTransport(
        {
            "/oauth/authorize": PsnHttpResponse(
                302,
                {"location": "com.scee.psxandroid.scecompcall://redirect?code=v3.TESTCODE"},
                b"",
            ),
            "/oauth/token": PsnHttpResponse(
                200, {}, json.dumps({"access_token": "bearer-test-token"}).encode("utf-8")
            ),
            "/trophyTitles": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "trophyTitles": [
                            {
                                "npCommunicationId": "NPWR40000_00",
                                "trophyTitleName": "Astro Bot",
                                "trophyTitlePlatform": "PS5",
                                "npServiceName": "trophy2",
                            }
                        ]
                    }
                ).encode("utf-8"),
            ),
            "/users/me/npCommunicationIds/NPWR40000_00/trophyGroups/all/trophies": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "trophies": [
                            {"trophyId": 0, "earned": False, "trophyEarnedRate": "4.6"},
                            {"trophyId": 1, "earned": True, "trophyEarnedRate": "82.3"},
                        ]
                    }
                ).encode("utf-8"),
            ),
        }
    )

    g_upd, r_upd = sync_psn_rarity_for_database(
        conn, npsso="n" * 64, data_dir=tmp_path, transport=transport
    )
    assert (g_upd, r_upd) == (1, 2)
    rates = {
        r["key"]: r["rarity_percent"]
        for r in conn.execute("SELECT key, rarity_percent FROM achievements WHERE game_id = ?", (gid,))
    }
    assert rates == {"psn_NPWR40000_00_0": 4.6, "psn_NPWR40000_00_1": 82.3}


def test_sync_psn_hidden_and_descriptions_backfills_trophy_hidden(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    from achievement_tracker.adapters.psn import sync_psn_hidden_and_descriptions
    from achievement_tracker.plugins import ImportedAchievement
    from achievement_tracker.registry import set_external_id
    from achievement_tracker.unlocks import record_imported_achievements

    gid = add_game(conn, "Astro Bot", clock=clock)
    set_external_id(conn, gid, "psn", "NPWR40000_00", extra={"np_service_name": "trophy2"}, clock=clock)
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement("psn_NPWR40000_00_1", "Secret Boss", None, False, platform="psn", grade="gold", is_hidden=False),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="psn",
        clock=clock,
    )

    set_plugin_enabled(tmp_path, "psn", True)
    transport = FakePsnTransport(
        {
            "/oauth/authorize": PsnHttpResponse(
                302, {"location": "com.scee.psxandroid.scecompcall://redirect?code=v3.TESTCODE"}, b""
            ),
            "/oauth/token": PsnHttpResponse(
                200, {}, json.dumps({"access_token": "bearer-test-token"}).encode("utf-8")
            ),
            "/npCommunicationIds/NPWR40000_00/trophyGroups/all/trophies": PsnHttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "trophies": [
                            {
                                "trophyId": 1,
                                "trophyName": "Secret Boss",
                                "trophyDetail": "Defeat the hidden boss in the final galaxy.",
                                "trophyType": "gold",
                                "trophyHidden": True,
                            }
                        ]
                    }
                ).encode("utf-8"),
            ),
        }
    )

    g_upd, r_upd = sync_psn_hidden_and_descriptions(
        conn, npsso="n" * 64, data_dir=tmp_path, transport=transport
    )
    assert (g_upd, r_upd) == (1, 1)
    row = conn.execute("SELECT is_hidden, description FROM achievements WHERE game_id = ?", (gid,)).fetchone()
    assert int(row["is_hidden"]) == 1
    assert row["description"] == "Defeat the hidden boss in the final galaxy."


def test_auto_sync_psn_catalog_resolves_via_store_and_lookup_handle(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    from achievement_tracker.adapters.psn import (
        auto_sync_psn_catalog_for_game,
        load_psn_lookup_handles,
        save_psn_lookup_handles,
    )

    gid = add_game(conn, "Phantom Blade Zero", clock=clock)
    set_plugin_enabled(tmp_path, "psn", True)

    assert save_psn_lookup_handles(tmp_path, ["TrophyGuide", "trophyguide"]) == ["TrophyGuide"]
    assert load_psn_lookup_handles(tmp_path) == ["TrophyGuide"]
    with pytest.raises(ValueError):
        save_psn_lookup_handles(tmp_path, ["bad handle!"])

    class AutoPsnTransport:
        def request(self, method, url, *, headers=None, body=None, follow_redirects=True, timeout=15.0):
            if "/oauth/authorize" in url:
                return PsnHttpResponse(
                    302, {"location": "com.scee.psxandroid.scecompcall://redirect?code=v3.TESTCODE"}, b""
                )
            if "/oauth/token" in url:
                return PsnHttpResponse(200, {}, json.dumps({"access_token": "tok"}).encode("utf-8"))
            if "/universalSearch" in url:
                req_doc = json.loads((body or b"{}").decode("utf-8"))
                dom = req_doc["domainRequests"][0]["domain"]
                if dom == "MobileGames":
                    return PsnHttpResponse(
                        200,
                        {},
                        json.dumps(
                            {
                                "domainResponses": [
                                    {
                                        "results": [
                                            {
                                                "conceptMetadata": {
                                                    "nameEn": "Phantom Blade Zero",
                                                    "products": ["UB2134-PPSA34579_00-0000000000000001"],
                                                }
                                            }
                                        ]
                                    }
                                ]
                            }
                        ).encode("utf-8"),
                    )
                if dom == "SocialAllAccounts":
                    return PsnHttpResponse(
                        200,
                        {},
                        json.dumps(
                            {
                                "domainResponses": [
                                    {
                                        "results": [
                                            {"socialMetadata": {"onlineId": "TrophyGuide", "accountId": "999001"}}
                                        ]
                                    }
                                ]
                            }
                        ).encode("utf-8"),
                    )
            if "/users/me/titles/trophyTitles" in url:
                return PsnHttpResponse(200, {}, json.dumps({"titles": [{"trophyTitles": []}]}).encode("utf-8"))
            if "/users/999001/titles/trophyTitles" in url:
                return PsnHttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "titles": [
                                {
                                    "npTitleId": "PPSA34579_00",
                                    "trophyTitles": [
                                        {
                                            "npCommunicationId": "NPWR62534_00",
                                            "npServiceName": "trophy2",
                                            "trophyTitlePlatform": "PS5",
                                        }
                                    ],
                                }
                            ]
                        }
                    ).encode("utf-8"),
                )
            if "/npCommunicationIds/NPWR62534_00/trophyGroups/all/trophies" in url:
                return PsnHttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "trophies": [
                                {"trophyId": 0, "trophyName": "Defy Destiny", "trophyDetail": "Earn all trophies.", "trophyType": "platinum"},
                                {"trophyId": 1, "trophyName": "The Hunt", "trophyDetail": "Defeat the Hunt.", "trophyType": "bronze"},
                            ]
                        }
                    ).encode("utf-8"),
                )
            return PsnHttpResponse(404, {}, b"{}")

    np_id, svc, defs = auto_sync_psn_catalog_for_game(
        conn,
        game_id=gid,
        game_name="Phantom Blade Zero",
        npsso="n" * 64,
        data_dir=tmp_path,
        transport=AutoPsnTransport(),
        clock=clock,
    )
    assert (np_id, svc, defs) == ("NPWR62534_00", "trophy2", 2)
    assert find_game_by_external_id(conn, "psn", "NPWR62534_00").id == gid


def test_auto_match_psn_catalogs_batch_played_only(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    from achievement_tracker.adapters.psn import auto_match_psn_catalogs, save_psn_lookup_handles

    played_gid = add_game(conn, "Phantom Blade Zero", clock=clock)
    _unplayed_gid = add_game(conn, "Unplayed Indie Game", clock=clock)
    # Record a session on played_gid so played_only=True targets ONLY Phantom Blade Zero
    conn.execute(
        "INSERT INTO sessions (game_id, started_at, ended_at, end_reason) "
        "VALUES (?, '2026-06-01T10:00:00.000Z', '2026-06-01T11:00:00.000Z', 'process_exit')",
        (played_gid,),
    )
    conn.commit()
    set_plugin_enabled(tmp_path, "psn", True)
    save_psn_lookup_handles(tmp_path, ["TrophyGuide"])

    class BatchTransport:
        def request(
            self,
            method: str,
            url: str,
            *,
            headers=None,
            body=None,
            follow_redirects: bool = True,
            timeout: float = 20.0,
        ):
            if "/oauth/authorize" in url:
                return PsnHttpResponse(
                    302,
                    {"location": "com.scee.psxandroid.scecompcall://redirect?code=v3.BATCH"},
                    b"",
                )
            if "/oauth/token" in url:
                return PsnHttpResponse(200, {}, json.dumps({"access_token": "tok-batch"}).encode("utf-8"))
            if "/friends" in url:
                return PsnHttpResponse(200, {}, json.dumps({"friends": []}).encode("utf-8"))
            if "/universalSearch" in url and body:
                payload = json.loads(body.decode("utf-8"))
                dom = payload["domainRequests"][0]["domain"]
                if dom == "SocialAllAccounts":
                    return PsnHttpResponse(
                        200,
                        {},
                        json.dumps(
                            {
                                "domainResponses": [
                                    {"results": [{"socialMetadata": {"onlineId": "TrophyGuide", "accountId": "888001"}}]}
                                ]
                            }
                        ).encode("utf-8"),
                    )
                if dom == "MobileGames":
                    return PsnHttpResponse(
                        200,
                        {},
                        json.dumps(
                            {
                                "domainResponses": [
                                    {
                                        "results": [
                                            {
                                                "conceptMetadata": {
                                                    "nameEn": "Phantom Blade Zero",
                                                    "products": ["UB2134-PPSA34579_00-0000000000000001"],
                                                }
                                            }
                                        ]
                                    }
                                ]
                            }
                        ).encode("utf-8"),
                    )
            if "/users/me/titles/trophyTitles" in url:
                return PsnHttpResponse(200, {}, json.dumps({"titles": []}).encode("utf-8"))
            if "/users/888001/titles/trophyTitles" in url:
                return PsnHttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "titles": [
                                {
                                    "npTitleId": "PPSA34579_00",
                                    "trophyTitles": [
                                        {"npCommunicationId": "NPWR62534_00", "npServiceName": "trophy2"}
                                    ],
                                }
                            ]
                        }
                    ).encode("utf-8"),
                )
            if "/npCommunicationIds/NPWR62534_00/trophyGroups/all/trophies" in url:
                return PsnHttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "trophies": [
                                {"trophyId": 0, "trophyName": "Defy Destiny", "trophyType": "platinum"},
                                {"trophyId": 1, "trophyName": "The Hunt", "trophyType": "bronze"},
                            ]
                        }
                    ).encode("utf-8"),
                )
            return PsnHttpResponse(404, {}, b"{}")

    summary = auto_match_psn_catalogs(
        conn,
        npsso="n" * 64,
        data_dir=tmp_path,
        played_only=True,
        transport=BatchTransport(),
        clock=clock,
    )
    assert summary.checked == 1
    assert summary.matched == 1
    assert summary.unmatched == 0
    assert summary.definitions_imported == 2
    assert find_game_by_external_id(conn, "psn", "NPWR62534_00").id == played_gid
