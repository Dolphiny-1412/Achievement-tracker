from __future__ import annotations

import json
import sqlite3
import struct
import sys
from pathlib import Path

import pytest

from achievement_tracker.adapters import HttpResponse
from achievement_tracker.cli import main as cli_main
from achievement_tracker.game_icons import (
    dib_icon_to_png,
    extract_exe_icon_png,
    sync_game_icons,
)
from achievement_tracker.registry import add_executable, add_game, set_external_id
from achievement_tracker.server import build_summary, build_v1_games

FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
FAKE_JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


class FakeFetcher:
    def __init__(self, responses: dict[str, HttpResponse]) -> None:
        self._responses = responses

    def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
        for k, v in self._responses.items():
            if k in url:
                return v
        return HttpResponse(404, b"")


def test_dib_icon_to_png_converts_32bit_bgra_bitmap() -> None:
    # Build a minimal valid 2x2 32-bit BGRA Windows RT_ICON DIB (height=4 = 2*2)
    header = struct.pack("<IiiHHIIiiII", 40, 2, 4, 1, 32, 0, 16, 0, 0, 0, 0)
    # 4 BGRA pixels (2 rows x 2 cols, non-zero alpha) + 2 rows of 4-byte AND mask
    pixels = bytes([0, 128, 255, 255] * 4)
    and_mask = b"\x00" * 8
    png = dib_icon_to_png(header + pixels + and_mask)
    assert png is not None
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert b"IHDR" in png and b"IDAT" in png and b"IEND" in png


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PE resource test")
def test_extract_exe_icon_png_reads_windows_executable() -> None:
    exe = Path(sys.executable)
    png = extract_exe_icon_png(exe)
    assert png is not None
    assert png.startswith(b"\x89PNG\r\n\x1a\n")


def test_sync_game_icons_uses_all_four_sources_and_exposes_routes(
    conn: sqlite3.Connection, tmp_path: Path, clock
) -> None:
    cache = tmp_path / "icons"

    # 1. PSN game with explicit games.icon_url
    g_psn = add_game(conn, "Astro Bot", clock=clock)
    conn.execute(
        "UPDATE games SET icon_url = ? WHERE id = ?",
        ("https://image.api.playstation.com/astro.png", g_psn),
    )

    # 2. Local PC game with an executable
    g_exe = add_game(conn, "Lethal Company", clock=clock)
    fake_exe = tmp_path / "LC" / "Lethal Company.exe"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_bytes(b"MZ")
    add_executable(conn, g_exe, exe_path=str(fake_exe), clock=clock)

    # 3. Steam game with offline librarycache art
    g_steam = add_game(conn, "Elden Ring", clock=clock)
    set_external_id(conn, g_steam, "steam", "1245620", clock=clock)
    steam_root = tmp_path / "Steam"
    lc_dir = steam_root / "appcache" / "librarycache" / "1245620"
    lc_dir.mkdir(parents=True)
    (lc_dir / "header.jpg").write_bytes(FAKE_JPG)

    # 4. Console-only game with ONLY a cached Platinum trophy icon (plus a legacy leaked
    #    psn/... path on games.icon_path): must NOT reuse achievement icons as game icons!
    g_plat = add_game(conn, "Bloodborne", clock=clock)
    plat_rel = "psn/" + ("a" * 24) + ".png"
    (cache / "psn").mkdir(parents=True)
    (cache / plat_rel).write_bytes(FAKE_PNG)
    conn.execute("UPDATE games SET icon_path = ? WHERE id = ?", (plat_rel, g_plat))
    conn.execute(
        """
        INSERT INTO achievements (game_id, source, key, title, platform, grade, icon_path, created_at)
        VALUES (?, 'platform_import', 'bb_plat', 'Bloodborne', 'psn', 'platinum', ?, '2026-01-01T00:00:00.000Z')
        """,
        (g_plat, plat_rel),
    )
    conn.commit()

    fetcher = FakeFetcher({"astro.png": HttpResponse(200, FAKE_PNG)})
    res = sync_game_icons(
        conn,
        cache_dir=cache,
        fetcher=fetcher,
        steam_root=steam_root,
        exe_extractor=lambda p: FAKE_PNG if p == fake_exe else None,
    )
    assert res.downloaded == 1
    assert res.extracted_exe == 1
    assert res.from_steam_cache == 1
    assert res.from_trophy_fallback == 0
    assert res.failed == 1

    # Second run is idempotent (3 real game icons already set, Bloodborne stays None)
    res2 = sync_game_icons(conn, cache_dir=cache, fetcher=fetcher, steam_root=steam_root)
    assert res2.already_set == 3 and res2.failed == 1

    # Summary & /api/v1/games both expose local /api/icons/games/... routes for real game icons,
    # and None (clean initials tile) for Bloodborne instead of leaking its Platinum trophy icon!
    summary_games = {g["id"]: g for g in build_summary(conn, clock=clock)["games"]}
    v1_games = {g["id"]: g for g in build_v1_games(conn, clock=clock)["games"]}
    for gid in (g_psn, g_exe, g_steam):
        assert summary_games[gid]["icon"].startswith("/api/icons/games/")
        assert v1_games[gid]["icon"] == summary_games[gid]["icon"]
    assert summary_games[g_plat]["icon"] is None
    assert v1_games[g_plat]["icon"] is None


def test_cli_sync_game_icons(conn, db_path: Path, capsys) -> None:
    add_game(conn, "Empty Game")
    assert cli_main(["--db", str(db_path), "sync-game-icons", "--offline"]) == 0
    assert "game icons synced" in capsys.readouterr().out


def test_save_custom_game_icon_validates_and_saves(conn, tmp_path: Path) -> None:
    import pytest

    from achievement_tracker.game_icons import save_custom_game_icon

    gid = add_game(conn, "Custom Art Game")
    cache = tmp_path / "icons"

    rel = save_custom_game_icon(conn, gid, FAKE_PNG, cache_dir=cache)
    assert rel.startswith("games/") and rel.endswith(".png")
    assert (cache / rel).is_file()
    row = conn.execute("SELECT icon_path FROM games WHERE id = ?", (gid,)).fetchone()
    assert row["icon_path"] == rel

    # Reject SVG/non-raster payloads and empty payloads
    with pytest.raises(ValueError, match="PNG, JPEG, WebP, or GIF"):
        save_custom_game_icon(conn, gid, b"<svg><script>alert(1)</script></svg>", cache_dir=cache)
    with pytest.raises(ValueError, match="empty"):
        save_custom_game_icon(conn, gid, b"", cache_dir=cache)


def test_hd_game_art_skips_32x32_and_caches_hero_banner_with_aspect(conn, tmp_path: Path, clock) -> None:
    import struct

    from achievement_tracker.game_icons import (
        cached_icon_aspect,
        classify_aspect,
        find_local_steam_game_art,
        read_image_dimensions,
    )

    def make_png_with_dims(w: int, h: int) -> bytes:
        return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x00" * 16

    tiny_32 = make_png_with_dims(32, 32)
    hd_wide = make_png_with_dims(616, 353)
    hero_wide = make_png_with_dims(1920, 620)
    ps5_sq = make_png_with_dims(512, 512)

    assert read_image_dimensions(hd_wide) == (616, 353)
    assert classify_aspect(616, 353) == "wide"
    assert classify_aspect(512, 512) == "square"
    assert classify_aspect(600, 900) == "tall"

    steam_root = tmp_path / "Steam"
    app_dir = steam_root / "appcache" / "librarycache" / "2358720"
    app_dir.mkdir(parents=True)
    # Only a tiny 32x32 shortcut icon exists locally -> must be skipped!
    (app_dir / "deadbeef.png").write_bytes(tiny_32)
    assert find_local_steam_game_art("2358720", steam_root=steam_root) is None

    gid_steam = add_game(conn, "Black Myth: Wukong", clock=clock)
    set_external_id(conn, gid_steam, "steam", "2358720", clock=clock)
    gid_ps5 = add_game(conn, "Astro Bot", clock=clock)
    conn.execute("UPDATE games SET icon_url = ? WHERE id = ?", ("https://image.api.playstation.com/astro512.png", gid_ps5))
    conn.commit()

    cache = tmp_path / "icons"
    fetcher = FakeFetcher(
        {
            "2358720/capsule_616x353.jpg": HttpResponse(200, hd_wide),
            "2358720/library_hero.jpg": HttpResponse(200, hero_wide),
            "astro512.png": HttpResponse(200, ps5_sq),
        }
    )
    res = sync_game_icons(conn, cache_dir=cache, fetcher=fetcher, steam_root=steam_root)
    assert res.downloaded == 2

    summary = build_summary(conn, clock=clock, cache_dir=cache)
    by_id = {g["id"]: g for g in summary["games"]}
    assert by_id[gid_steam]["icon_aspect"] == "wide"
    assert by_id[gid_steam]["hero_icon"].startswith("/api/icons/games/")
    # Sidebar uses the compact 32x32 square shortcut icon, separate from the 616x353 Game Page cover!
    assert by_id[gid_steam]["sidebar_icon"].startswith("/api/icons/games/")
    assert by_id[gid_steam]["sidebar_icon"] != by_id[gid_steam]["icon"]
    assert by_id[gid_ps5]["icon_aspect"] == "square"
    assert by_id[gid_ps5]["sidebar_icon"] == by_id[gid_ps5]["icon"]
    assert by_id[gid_ps5]["hero_icon"] is None
    assert cached_icon_aspect(cache, conn.execute("SELECT icon_path FROM games WHERE id = ?", (gid_steam,)).fetchone()[0]) == "wide"
