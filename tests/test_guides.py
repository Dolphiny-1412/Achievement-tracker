from __future__ import annotations

import json
from pathlib import Path

import pytest

from achievement_tracker.adapters import HttpResponse
from achievement_tracker.db import open_database
from achievement_tracker.dedup import load_deduplicated_achievements
from achievement_tracker.guides import (
    _guide_title_matches_game,
    parse_trophy_guide_html,
    set_achievement_how_to_earn,
    sync_how_to_earn_for_game,
)
from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.registry import add_game
from achievement_tracker.server import build_achievements, make_server
from achievement_tracker.unlocks import record_imported_achievements


SAMPLE_GUIDE_HTML = """
<table>
<tr>
  <td><img src="icon1.png" /></td>
  <td>Elemer of the Briar<br />Defeated Elemer of the Briar</td>
  <td><img src="bronze.png" /></td>
</tr>
<tr>
  <td colspan="3">
    <iframe src="//youtube.com/embed/abc"></iframe>
    <p>The <strong>optional Boss</strong> Elemer of the Briar can be found in <strong>The Shaded Castle</strong> in Altus Plateau.</p>
    <p>» <a href="/boss-guide">Elden Ring Boss Guide</a></p>
  </td>
</tr>
<tr>
  <td><img src="icon2.png" /></td>
  <td>Enduring Echoes<br />Three bells sound, lost souls bound.</td>
  <td><img src="bronze.png" /></td>
</tr>
<tr>
  <td colspan="3">
    Ring all three bells in Chapter 1 (Guanyin Temple secret area) and defeat Elder Jinchi.
  </td>
</tr>
</table>
"""


def test_parse_trophy_guide_html_extracts_clean_walkthroughs() -> None:
    entries = parse_trophy_guide_html(SAMPLE_GUIDE_HTML)
    assert "Elemer of the Briar" in entries
    assert "The Shaded Castle" in entries["Elemer of the Briar"]
    assert "youtube" not in entries["Elemer of the Briar"].lower()
    assert "»" not in entries["Elemer of the Briar"]
    assert "Elder Jinchi" in entries["Enduring Echoes"]


def test_guide_title_matching_enforces_sequel_guard() -> None:
    assert _guide_title_matches_game("Elden Ring", "Elden Ring Trophy Guide & Roadmap")
    assert _guide_title_matches_game("Sekiro™: Shadows Die Twice", "Sekiro Shadows Die Twice Trophy Guide & Roadmap")
    assert _guide_title_matches_game("Black Myth: Wukong", "Black Myth: Wukong Trophy Guide & Roadmap")
    assert not _guide_title_matches_game("Elden Ring", "Elden Ring Nightreign Trophy Guide & Roadmap")
    assert not _guide_title_matches_game("Marvel's Spider-Man 2", "Marvel's Spider-Man Trophy Guide & Roadmap")
    assert not _guide_title_matches_game("Sekiro", "Lies of P Trophy Guide & Roadmap")


def test_sync_how_to_earn_and_manual_override_across_platforms(tmp_path: Path) -> None:
    conn = open_database(tmp_path / "tracker.db")
    try:
        gid = add_game(conn, "Elden Ring")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("p1", "Elemer of the Briar", "Defeated Elemer of the Briar", True, platform="psn", grade="bronze", is_hidden=True),
                ImportedAchievement("p2", "Enduring Echoes", "Three bells sound.", False, platform="psn", grade="bronze", is_hidden=True),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
        )
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("s1", "Elemer of the Briar", "Defeated Elemer of the Briar", False, platform="steam", is_hidden=True),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )

        class FakeGuideFetcher:
            def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
                if "slug=elden-ring-trophy-guide-roadmap" in url:
                    return HttpResponse(
                        200,
                        json.dumps(
                            [
                                {
                                    "id": 1,
                                    "slug": "elden-ring-trophy-guide-roadmap",
                                    "title": {"rendered": "Elden Ring Trophy Guide &amp; Roadmap"},
                                    "content": {"rendered": SAMPLE_GUIDE_HTML},
                                }
                            ]
                        ).encode("utf-8"),
                    )
                return HttpResponse(200, b"[]")

        res = sync_how_to_earn_for_game(conn, gid, fetcher=FakeGuideFetcher())
        assert res.matched == 2
        assert res.source_label == "PowerPyx Trophy Guide"

        ded = {a["title"]: a for a in load_deduplicated_achievements(conn, game_id=gid)}
        assert "Shaded Castle" in ded["Elemer of the Briar"]["how_to_earn"]
        assert ded["Elemer of the Briar"]["how_to_earn_source"] == "PowerPyx Trophy Guide"

        # Player custom note overrides & is preserved across cross-platform siblings and future guide syncs
        aid = ded["Elemer of the Briar"]["achievement_id"]
        saved = set_achievement_how_to_earn(conn, aid, "Defeated the Marias boss in The Shaded Castle")
        assert saved == "Defeated the Marias boss in The Shaded Castle"

        res2 = sync_how_to_earn_for_game(conn, gid, fetcher=FakeGuideFetcher())
        assert res2.matched == 1  # Elemer skipped because user note is protected!

        ach_view = build_achievements(conn, game_id=gid)["catalog"]
        by_t = {a["title"]: a for a in ach_view}
        assert by_t["Elemer of the Briar"]["how_to_earn"] == "Defeated the Marias boss in The Shaded Castle"
        assert by_t["Elemer of the Briar"]["how_to_earn_source"] == "user"
    finally:
        conn.close()


def test_server_guide_and_how_to_earn_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.client
    import threading

    from achievement_tracker import server as server_mod
    from achievement_tracker.guides import GuideSyncSummary

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "Elden Ring")
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[ImportedAchievement("k1", "Elemer of the Briar", "Defeated Elemer of the Briar", True, platform="steam", is_hidden=True)],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="steam",
    )
    aid = int(conn.execute("SELECT id FROM achievements WHERE key = 'k1'").fetchone()[0])
    conn.close()

    srv = make_server(db_path, port=0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        port = srv.server_address[1]

        def req(method: str, path: str, payload: dict | None = None, token: str | None = None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                body = json.dumps(payload).encode("utf-8") if payload is not None else b""
                headers = {"Host": f"127.0.0.1:{port}"}
                if payload is not None:
                    headers["Content-Type"] = "application/json"
                    headers["Content-Length"] = str(len(body))
                if token:
                    headers["X-CSRF-Token"] = token
                c.request(method, path, body=body if payload is not None else None, headers=headers)
                r = c.getresponse()
                return r.status, json.loads(r.read().decode("utf-8"))
            finally:
                c.close()

        _, csrf_doc = req("GET", "/api/csrf")
        token = csrf_doc["csrf_token"]

        st, doc = req(
            "POST",
            "/api/actions/set-how-to-earn",
            {"achievement_id": aid, "text": "Defeated the Marias boss"},
            token=token,
        )
        assert st == 200
        assert doc["how_to_earn"] == "Defeated the Marias boss"
        assert doc["how_to_earn_source"] == "user"

        st, ach_doc = req("GET", f"/api/achievements?game_id={gid}")
        assert st == 200
        assert ach_doc["catalog"][0]["how_to_earn"] == "Defeated the Marias boss"

        monkeypatch.setattr(
            server_mod,
            "sync_how_to_earn_for_game",
            lambda _c, g: GuideSyncSummary(g, "Elden Ring", 42, 42, "Elden Ring Trophy Guide", "PowerPyx Trophy Guide"),
        )
        st, gdoc = req("POST", "/api/actions/fetch-game-guides", {"game_id": gid}, token=token)
        assert st == 200
        assert gdoc["matched"] == 42 and gdoc["source_label"] == "PowerPyx Trophy Guide"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


SAMPLE_STEAM_LIST_HTML = """
<div class="workshopItem">
  <a href="https://steamcommunity.com/sharedfiles/filedetails/?id=11111" data-publishedfileid="11111">
    <div class="workshopItemTitle">Interactive Map</div>
  </a>
</div>
<div class="workshopItem">
  <a href="https://steamcommunity.com/sharedfiles/filedetails/?id=2881385189" data-publishedfileid="2881385189">
    <div class="workshopItemTitle">SIGNALIS 100% Achievement Guide</div>
  </a>
</div>
"""

SAMPLE_STEAM_GUIDE_HTML = """
<div class="workshopItemTitle">SIGNALIS 100% Achievement Guide</div>
<div class="creatorsBlock">
  <div class="friendBlockContent">BunnyBot 5000<br><span class="friendSmallText">Offline</span></div>
</div>
<div class="subSection detailBox">
  <div class="subSectionTitle">Story Achievements</div>
  <div class="subSectionDesc">
    These achievements are unlocked via story progression and cannot be missed.
    <b>SYNCHRONIZITÄT</b><br>How to: Finish the prologue and begin Part 1. Not missable.
  </div>
</div>
<div class="subSection detailBox">
  <div class="subSectionTitle">Missable Achievements</div>
  <div class="subSectionDesc">
    <b>EINHORN</b><br>How to: Collect the 12mm Einhorn revolver in the safe before leaving Nowhere.
    <b>UBERLEBEN</b><br>How to: Finish the game on Survival difficulty with classic inventory.
  </div>
</div>
"""


def test_steam_community_guide_fallback_credits_uploader_and_flags_missables(tmp_path: Path) -> None:
    from achievement_tracker.guides import (
        _section_title_is_missable,
        _text_indicates_missable,
        extract_steam_guide_credit,
        parse_steam_guide_html,
        parse_steam_guide_list_html,
    )
    from achievement_tracker.registry import set_external_id

    # Verify missable negation safety
    assert _section_title_is_missable("Missable Achievements") is True
    assert _section_title_is_missable("Non-Missable Story Achievements") is False
    assert _text_indicates_missable("[Missable] Collect before the final boss.") is True
    assert _text_indicates_missable("This achievement cannot be missed during the story.") is False
    assert _text_indicates_missable("Not missable — unlocks automatically.") is False

    # Verify guide ranking prefers 100% Achievement Guide over Interactive Map
    ranked = parse_steam_guide_list_html(SAMPLE_STEAM_LIST_HTML)
    assert ranked[0] == ("2881385189", "SIGNALIS 100% Achievement Guide")

    gtitle, author = extract_steam_guide_credit(SAMPLE_STEAM_GUIDE_HTML)
    assert gtitle == "SIGNALIS 100% Achievement Guide"
    assert author == "BunnyBot 5000"

    entries, missables = parse_steam_guide_html(
        SAMPLE_STEAM_GUIDE_HTML,
        ["SYNCHRONIZITÄT", "EINHORN", "UBERLEBEN"],
    )
    assert "Finish the prologue" in entries["SYNCHRONIZITÄT"]
    assert "12mm Einhorn revolver" in entries["EINHORN"]
    assert "einhorn" in missables
    assert "uberleben" in missables
    assert "synchronizitat" not in missables

    # Full DB fallback flow: PowerPyx returns [], Steam Community Guide fills requirements + missables + credit
    conn = open_database(tmp_path / "steam_guides.db")
    try:
        gid = add_game(conn, "SIGNALIS")
        set_external_id(conn, gid, "steam", "1262350")
        record_imported_achievements(
            conn,
            game_id=gid,
            items=[
                ImportedAchievement("steam_1262350_A", "SYNCHRONIZITÄT", "Receive an important message.", False, platform="steam"),
                ImportedAchievement("steam_1262350_B", "EINHORN", "Rule of Six.", False, platform="steam"),
                ImportedAchievement("steam_1262350_C", "UBERLEBEN", "Survive.", False, platform="steam"),
            ],
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
        )

        class FakeMixedFetcher:
            def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
                if "powerpyx.com" in url:
                    return HttpResponse(200, b"[]")
                if "/app/1262350/guides/" in url:
                    return HttpResponse(200, SAMPLE_STEAM_LIST_HTML.encode("utf-8"))
                if "id=2881385189" in url:
                    return HttpResponse(200, SAMPLE_STEAM_GUIDE_HTML.encode("utf-8"))
                return HttpResponse(404, b"")

        res = sync_how_to_earn_for_game(conn, gid, fetcher=FakeMixedFetcher())
        assert res.matched == 3
        assert res.missable_marked == 2
        assert res.guide_author == "BunnyBot 5000"
        assert res.source_label == 'Steam Community Guide by BunnyBot 5000 ("SIGNALIS 100% Achievement Guide")'

        # Verify missable filter on build_achievements
        miss_view = build_achievements(conn, game_id=gid, hidden="missable")["catalog"]
        assert {a["title"] for a in miss_view} == {"EINHORN", "UBERLEBEN"}
        assert all(a["missable"] is True for a in miss_view)
        assert all("BunnyBot 5000" in (a["how_to_earn_source"] or "") for a in miss_view)
    finally:
        conn.close()


def test_steam_guide_untagged_fallback_plain_lines_roadmap_missables_and_429(tmp_path: Path) -> None:
    from achievement_tracker.guides import GuideRateLimitError, fetch_steam_community_guide, parse_steam_guide_html

    # Plain-line + <u> + Roadmap "Missable achievements: ..." parser coverage
    guide_html = """
    <div class="workshopItemTitle">Papers, Please - 100% Achievement Guide</div>
    <div class="friendBlockContent">Inspector Arstotzka<br><span>Online</span></div>
    <div class="subSection detailBox">
      <div class="subSectionTitle">Roadmap</div>
      <div class="subSectionDesc">
        Missable achievements: Snowier Pastures, Too Honest.
      </div>
    </div>
    <div class="subSection detailBox">
      <div class="subSectionTitle">Tokens</div>
      <div class="subSectionDesc">
        <ul>
          <li>Antegria Token - Let the husband and wife both cross on Day 4.</li>
          <li><u>Snowier Pastures</u><br>Escape to Obristan with your entire family on Day 29.</li>
        </ul>
      </div>
    </div>
    """
    entries, missables = parse_steam_guide_html(
        guide_html, ["Antegria Token", "Snowier Pastures", "Too Honest"]
    )
    assert "husband and wife" in entries["Antegria Token"]
    assert "Escape to Obristan" in entries["Snowier Pastures"]
    assert "snowier pastures" in missables
    assert "too honest" in missables
    assert "antegria token" not in missables

    # Untagged guide fallback: requiredtags[]=Achievements returns empty, searchtext=achievement finds it
    untagged_list_html = """
    <a class="workshopItemCollection" href="https://steamcommunity.com/sharedfiles/filedetails/?id=2199697843">
      <div class="workshopItemTitle">Papers, Please - 100% Achievement Guide</div>
    </a>
    """

    class FakeUntaggedFetcher:
        def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
            if "requiredtags[]=Achievements" in url:
                return HttpResponse(200, b"<html>no tagged guides</html>")
            if "searchtext=achievement" in url:
                return HttpResponse(200, untagged_list_html.encode("utf-8"))
            if "id=2199697843" in url:
                return HttpResponse(200, guide_html.encode("utf-8"))
            return HttpResponse(404, b"")

    res = fetch_steam_community_guide("239030", ["Antegria Token", "Snowier Pastures"], fetcher=FakeUntaggedFetcher())
    assert res is not None
    assert res.guide_author == "Inspector Arstotzka"
    assert "Antegria Token" in res.entries
    assert "snowier pastures" in res.missable_titles

    # HTTP 429 raises GuideRateLimitError with the discovered guide title instead of returning None
    class Fake429Fetcher:
        def get(self, url: str, *, timeout: float = 15.0) -> HttpResponse:
            if "/guides/" in url:
                return HttpResponse(200, untagged_list_html.encode("utf-8"))
            return HttpResponse(429, b"Too Many Requests")

    with pytest.raises(GuideRateLimitError, match="Papers, Please - 100% Achievement Guide"):
        fetch_steam_community_guide("239030", ["Antegria Token"], fetcher=Fake429Fetcher())
