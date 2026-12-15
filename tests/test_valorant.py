from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from achievement_tracker.adapters import AdapterError, HttpResponse
from achievement_tracker.adapters.valorant import (
    UrllibValorantTransport,
    ValorantSyncSummary,
    parse_match_for_player,
    sync_valorant_matches,
)
from achievement_tracker.db import open_database
from achievement_tracker.plugins import ImportedAchievement, PluginDisabledError, set_plugin_enabled
from achievement_tracker.registry import add_game
from achievement_tracker.server import build_achievements, make_server
from achievement_tracker.unlocks import manual_toggle_achievement_unlock, record_imported_achievements


def _sample_match(
    match_id: str = "match-001",
    *,
    kills: int = 24,
    headshots: int = 12,
    damage: int = 3800,
    won: bool = True,
    ace: bool = True,
    clutch: bool = True,
    flawless: bool = True,
    thrifty: bool = True,
    clutch_defuse: bool = True,
) -> dict:
    rounds = []
    if ace:
        rounds.append(
            {
                "winning_team": "Blue",
                "round_ceremony": "CeremonyAce",
                "player_stats": [
                    {
                        "player_puuid": "p-me",
                        "player_display_name": "Dolph#EUW",
                        "player_team": "Blue",
                        "kills": 5,
                        "damage": 750,
                        "ability_casts": {"c_casts": 1, "q_casts": 2, "e_casts": 1, "x_casts": 1},
                        "kill_events": [],
                    }
                ],
            }
        )
    if flawless:
        rounds.append(
            {
                "winning_team": "Blue",
                "round_ceremony": "CeremonyFlawless",
                "player_stats": [
                    {"player_puuid": "p-me", "player_team": "Blue", "kills": 1, "kill_events": []}
                ],
            }
        )
    if thrifty:
        rounds.append(
            {
                "winning_team": "Blue",
                "round_ceremony": "CeremonyThrifty",
                "player_stats": [
                    {"player_puuid": "p-me", "player_team": "Blue", "kills": 2, "kill_events": []}
                ],
            }
        )
    if clutch or clutch_defuse:
        rd: dict = {
            "winning_team": "Blue",
            "round_ceremony": "CeremonyClutch" if clutch else "CeremonyDefault",
            "player_stats": [
                {"player_puuid": "p-me", "player_team": "Blue", "kills": 2, "kill_events": []},
                {
                    "player_puuid": "p-enemy",
                    "player_team": "Red",
                    "kills": 1,
                    "kill_events": [{"victim_puuid": "p-mate"}],
                },
                {"player_puuid": "p-mate", "player_team": "Blue", "kills": 0, "kill_events": []},
            ],
        }
        if clutch_defuse:
            rd["plant_events"] = {"plant_time_in_round": 20_000}
            rd["defuse_events"] = {
                "defuse_time_in_round": 64_500,  # 44.5s elapsed -> 0.5s remaining (<1s)!
                "defused_by": {"puuid": "p-me", "display_name": "Dolph#EUW"},
            }
        rounds.append(rd)

    return {
        "metadata": {
            "matchid": match_id,
            "game_start": 1734200000,
        },
        "players": {
            "all_players": [
                {
                    "puuid": "p-me",
                    "name": "Dolph",
                    "tag": "EUW",
                    "team": "Blue",
                    "stats": {"kills": kills, "headshots": headshots},
                    "damage_made": damage,
                    "ability_casts": {"c_cast": 4, "q_cast": 6, "e_cast": 8, "x_cast": 2},
                }
            ]
        },
        "teams": {"blue": {"has_won": won}, "red": {"has_won": not won}},
        "rounds": rounds,
    }


def test_valorant_transport_rejects_disallowed_hosts() -> None:
    tr = UrllibValorantTransport()
    with pytest.raises(AdapterError, match="disallowed VALORANT host"):
        tr.get("https://evil.example/valorant/v3/matches/eu/a/b", headers={})
    with pytest.raises(AdapterError, match="disallowed VALORANT host"):
        tr.get("http://api.henrikdev.xyz/valorant/v3/matches/eu/a/b", headers={})


def test_valorant_plugin_disabled_by_default(conn, tmp_path: Path, clock) -> None:
    with pytest.raises(PluginDisabledError):
        sync_valorant_matches(
            conn,
            api_key="test-key",
            data_dir=tmp_path,
            name="Dolph",
            tag="EUW",
            region="eu",
            clock=clock,
        )


def test_parse_match_and_sync_unlocks_existing_psn_valorant_trophies_idempotently(
    conn, tmp_path: Path, clock
) -> None:
    # Seed existing PSN VALORANT trophies (like owner's real DB!)
    gid = add_game(conn, "VALORANT", clock=clock)
    record_imported_achievements(
        conn,
        game_id=gid,
        items=[
            ImportedAchievement("psn_0", "Who's next?", "Get 1 Kill", False, platform="psn", grade="bronze"),
            ImportedAchievement("psn_1", "And that's how it gets done!", "Win 1 Game", False, platform="psn", grade="bronze"),
            ImportedAchievement("psn_2", "Must I do everything?", "Get an Ace", False, platform="psn", grade="gold"),
            ImportedAchievement("psn_3", "Five in, five out.", "Get a Flawless", False, platform="psn", grade="bronze"),
            ImportedAchievement("psn_4", "I'm built different.", "Earn a Clutch", False, platform="psn", grade="silver"),
            ImportedAchievement("psn_5", "Next time we'll use wooden sticks!", "Get a Thrifty", False, platform="psn", grade="bronze"),
            ImportedAchievement("psn_6", "Beep beep beep, enough of that.", "Defuse <1s", False, platform="psn", grade="silver"),
            ImportedAchievement("psn_7", "Right between the eyes.", "Get 300 Headshots", False, platform="psn", grade="silver"),
        ],
        source="platform_import",
        origin="platform_import",
        verification_level="platform_verified",
        adapter_id="psn",
        clock=clock,
    )
    # Mark Ace temporarily as self_reported -> sync should upgrade it to rule_derived!
    ace_id = int(conn.execute("SELECT id FROM achievements WHERE key = 'psn_2'").fetchone()[0])
    manual_toggle_achievement_unlock(conn, ace_id, unlocked=True, clock=clock)

    set_plugin_enabled(tmp_path, "valorant", True)
    sample = _sample_match("m-101", kills=24, headshots=310, damage=5000)

    delta = parse_match_for_player(sample, name="Dolph", tag="EUW")
    assert delta is not None
    assert delta.aces == 1 and delta.flawless == 1 and delta.clutches == 1
    assert delta.thrifties == 1 and delta.clutch_defuses == 1
    assert delta.ability_casts == 20 and delta.ultimate_casts == 2

    class FakeValTransport:
        def get(self, url: str, *, headers, timeout: float = 20.0) -> HttpResponse:
            assert headers.get("Authorization") == "HDEV-TEST-KEY"
            return HttpResponse(200, json.dumps({"status": 200, "data": [sample]}).encode("utf-8"))

    res = sync_valorant_matches(
        conn,
        api_key="HDEV-TEST-KEY",
        data_dir=tmp_path,
        name="Dolph",
        tag="EUW",
        region="eu",
        transport=FakeValTransport(),
        clock=clock,
    )
    assert res.game_id == gid
    assert res.new_matches_processed == 1
    assert res.newly_unlocked == 8  # All 8 seeded trophies satisfied (including upgraded Ace!)
    assert res.stats["headshots"] == 310

    # Check unified catalog: Ace upgraded to rule_derived, awards real gold XP (not 0 XP!)
    cards = {c["title"]: c for c in build_achievements(conn, game_id=gid)["catalog"]}
    assert cards["Must I do everything?"]["unlocked"] is True
    assert cards["Must I do everything?"]["verification_level"] == "rule_derived"
    assert cards["Must I do everything?"]["xp"] > 0
    assert cards["Beep beep beep, enough of that."]["unlocked"] is True

    # Re-syncing the exact same match is 100% idempotent (0 new matches, counters unchanged!)
    res2 = sync_valorant_matches(
        conn,
        api_key="HDEV-TEST-KEY",
        data_dir=tmp_path,
        transport=FakeValTransport(),
        clock=clock,
    )
    assert res2.new_matches_processed == 0
    assert res2.newly_unlocked == 0
    assert res2.stats["headshots"] == 310


def test_valorant_server_status_and_sync_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from achievement_tracker import server as server_mod

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "VALORANT")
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

        st, vstatus = req("GET", "/api/valorant-status")
        assert st == 200
        assert vstatus["enabled"] is False
        assert "api_key" not in vstatus

        _, csrf_doc = req("GET", "/api/csrf")
        token = csrf_doc["csrf_token"]

        monkeypatch.setattr(
            server_mod,
            "sync_valorant_matches",
            lambda *_a, **_kw: ValorantSyncSummary(
                game_id=gid,
                matches_fetched=5,
                new_matches_processed=2,
                newly_unlocked=1,
                already_unlocked=4,
                unlocked_titles=("Must I do everything?",),
                stats={"matches": 2, "kills": 40, "wins": 1, "headshots": 18, "damage": 6200, "ability_casts": 30, "ultimate_casts": 4, "aces": 1, "flawless": 0, "clutches": 0, "thrifties": 0, "clutch_defuses": 0},
                region="eu",
                riot_id="Dolph#EUW",
            ),
        )
        st, doc = req(
            "POST",
            "/api/actions/sync-valorant",
            {"name": "Dolph", "tag": "EUW", "region": "eu"},
            token=token,
        )
        assert st == 200
        assert doc["newly_unlocked"] == 1
        assert doc["unlocked_titles"] == ["Must I do everything?"]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
