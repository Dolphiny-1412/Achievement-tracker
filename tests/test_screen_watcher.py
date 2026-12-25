"""Tests for opt-in offline Windows Screen Watcher (popup OCR + visual milestone rules)."""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from achievement_tracker.db import open_database
from achievement_tracker.plugins import ImportedAchievement
from achievement_tracker.registry import add_game, set_external_id
from achievement_tracker.screen_watcher import (
    LiveScreenWatcher,
    VisualMilestoneRule,
    add_custom_visual_rule,
    list_all_visual_rules,
    load_custom_visual_rules,
    match_milestone_rules,
    match_popup_ocr_to_achievements,
    remove_custom_visual_rule,
)
from achievement_tracker.server import make_server
from achievement_tracker.settings import load_user_settings, save_user_settings
from achievement_tracker.unlocks import record_imported_achievements


class _FakeOcrWorker:
    def __init__(self, frames: list[dict[str, str]]) -> None:
        self._frames = list(frames)
        self.running = False
        self.calls = 0

    def is_running(self) -> bool:
        return self.running

    def scan_zones(self, zones, *, force: bool = False) -> dict[str, str]:
        self.running = True
        self.calls += 1
        if not self._frames:
            return {}
        return self._frames.pop(0)

    def stop(self) -> None:
        self.running = False


def test_popup_ocr_matching_and_anti_false_positive_guards() -> None:
    locked = [
        {"key": "ACH_WIN", "title": "Win"},
        {"key": "ACH_BOSS", "title": "Slayer of Demons"},
        {"key": "ACH_HERO", "title": "Hero of the Realm"},
        {"key": "ACH_OX", "title": "Oxytocin"},
    ]

    # 1. Random HUD text in bottom-right without popup cue must NOT trigger short/normal titles
    hud_only = {"bottom_right": "Win 200G | Oxytocin x3 | HP 100"}
    assert match_popup_ocr_to_achievements(hud_only, locked) == []

    # 2. Explicit achievement popup cue triggers matching title (even with minor OCR typo)
    popup = {"bottom_right": "Achievement Unlocked\nSlayer of Dernons\n15G"}
    hits = match_popup_ocr_to_achievements(popup, locked)
    assert [h["key"] for h in hits] == ["ACH_BOSS"]

    # 3. Short title WITH popup cue matches cleanly on whole word
    popup_short = {"top_right": "Trophy Earned: Oxytocin (Bronze)"}
    hits2 = match_popup_ocr_to_achievements(popup_short, locked)
    assert [h["key"] for h in hits2] == ["ACH_OX"]

    # 4. Very distinctive 3+ word exact title (>= 12 chars) matches even if cue was cropped
    popup_long = {"top_center": "Hero of the Realm"}
    hits3 = match_popup_ocr_to_achievements(popup_long, locked)
    assert [h["key"] for h in hits3] == ["ACH_HERO"]


def test_milestone_rules_with_rolling_context_history() -> None:
    rule = VisualMilestoneRule(
        id="nr_gladius",
        game="ELDEN RING NIGHTREIGN",
        achievement_key="ACH_TRICEPHALOS",
        achievement_title="Tricephalos",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("GLADIUS", "TRICEPHALOS"),
        recent_window_seconds=90,
    )

    # Boss name seen 40s earlier, now victory banner flashes
    history = [(100.0, "gladius beast of night hp bar")]
    hits = match_milestone_rules(
        ocr_by_zone={"center": "NIGHTLORD FELLED"},
        recent_history=history,
        now_mono=140.0,
        rules=[rule],
    )
    assert [h.id for h in hits] == ["nr_gladius"]

    # Stale history (> 90s old) must NOT trigger
    stale_hits = match_milestone_rules(
        ocr_by_zone={"center": "NIGHTLORD FELLED"},
        recent_history=history,
        now_mono=250.0,
        rules=[rule],
    )
    assert stale_hits == []


def test_live_screen_watcher_off_by_default_and_records_honest_unlocks(tmp_path: Path) -> None:
    assert load_user_settings(tmp_path).screen_watcher_enabled is False

    conn = open_database(tmp_path / "tracker.db")
    try:
        gid = add_game(conn, "ELDEN RING NIGHTREIGN")
        set_external_id(conn, gid, "steam", "2622380")
        record_imported_achievements(
            conn,
            game_id=gid,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="steam",
            items=[
                ImportedAchievement(key="ACH_TRICEPHALOS", title="Tricephalos", description="Defeat Gladius", achieved=False),
                ImportedAchievement(key="ACH_POPUP", title="First Expedition", description="Finish day 1", achieved=False),
            ],
        )

        worker = _FakeOcrWorker(
            [
                {"center": "GLADIUS BEAST OF NIGHT"},
                {"center": "NIGHTLORD FELLED", "bottom_right": "Achievement Unlocked First Expedition"},
            ]
        )
        watcher = LiveScreenWatcher(data_dir=tmp_path, worker=worker, poll_interval_seconds=0.0)
        clock = lambda: datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

        # Disabled -> zero OCR calls!
        assert watcher.poll(conn, active_game_ids=[gid], enabled=False, clock=clock) == []
        assert worker.calls == 0

        # Frame 1: sees boss name (no unlock yet, stored in rolling RAM context)
        watcher._poll_interval = 0.0
        assert watcher.poll(conn, active_game_ids=[gid], enabled=True, clock=clock) == []
        assert worker.calls == 1

        # Frame 2: sees NIGHTLORD FELLED + corner popup -> unlocks BOTH with honest provenance!
        watcher._last_scan_mono = 0.0
        hits = watcher.poll(conn, active_game_ids=[gid], enabled=True, clock=clock)
        assert len(hits) == 1
        assert hits[0].newly_unlocked == 2

        rows = conn.execute(
            """
            SELECT a.source, a.key, u.origin, u.verification_level
            FROM achievements a
            JOIN achievement_unlocks u ON u.achievement_id = a.id
            WHERE a.game_id = ? AND a.source = 'game_connector'
            ORDER BY a.key
            """,
            (gid,),
        ).fetchall()
        assert [(r["key"], r["origin"], r["verification_level"]) for r in rows] == [
            ("ACH_POPUP", "connector", "connector_reported"),
            ("ACH_TRICEPHALOS", "connector", "connector_reported"),
        ]

        # Stopping when no active games cleans up worker
        watcher.poll(conn, active_game_ids=[], enabled=True, clock=clock)
        assert worker.is_running() is False
    finally:
        conn.close()


def test_custom_visual_rules_crud_and_server_api(tmp_path: Path) -> None:
    r = add_custom_visual_rule(
        tmp_path,
        game="Print I Love U",
        achievement_key="SECRET_CODE",
        achievement_title="Oxytocin",
        phrases=["OXYTOCIN"],
        zone="center",
    )
    assert len(load_custom_visual_rules(tmp_path)) == 1
    assert len(list_all_visual_rules(tmp_path)) >= 10
    assert remove_custom_visual_rule(tmp_path, r.id) is True
    assert load_custom_visual_rules(tmp_path) == []

    # Server endpoints
    db_path = tmp_path / "tracker.db"
    open_database(db_path).close()
    srv = make_server(db_path, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        st = json.loads(urllib.request.urlopen(f"{base}/api/screen-watcher").read().decode())
        assert st["enabled"] is False
        assert len(st["rules"]) >= 9

        csrf = json.loads(urllib.request.urlopen(f"{base}/api/csrf").read().decode())["csrf_token"]
        # Toggle setting on
        req = urllib.request.Request(
            f"{base}/api/actions/save-settings",
            data=json.dumps({"screen_watcher_enabled": True}).encode(),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            method="POST",
        )
        res = json.loads(urllib.request.urlopen(req).read().decode())
        assert res["settings"]["screen_watcher_enabled"] is True

        # Add + remove custom visual rule via API
        req_add = urllib.request.Request(
            f"{base}/api/actions/add-visual-rule",
            data=json.dumps(
                {
                    "game": "Sekiro",
                    "achievement_title": "Sword Saint, Isshin Ashina",
                    "phrases": "IMMORTALITY SEVERED",
                    "context_phrases": "ISSHIN",
                    "zone": "center",
                }
            ).encode(),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            method="POST",
        )
        added = json.loads(urllib.request.urlopen(req_add).read().decode())
        assert added["ok"] is True
        rid = added["rule"]["id"]

        req_del = urllib.request.Request(
            f"{base}/api/actions/remove-visual-rule",
            data=json.dumps({"rule_id": rid}).encode(),
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            method="POST",
        )
        deleted = json.loads(urllib.request.urlopen(req_del).read().decode())
        assert deleted["removed"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_replay_run_old_save_safeguard_and_screen_watcher_reunlock(tmp_path: Path) -> None:
    from achievement_tracker.runs import (
        list_game_runs,
        record_active_run_unlocks_by_keys,
        start_game_run,
    )

    conn = open_database(tmp_path / "tracker.db")
    try:
        gid = add_game(conn, "God of War Ragnarok")
        t_old = lambda: datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
        t_run = lambda: datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        t_later = lambda: datetime(2026, 6, 1, 10, 30, tzinfo=timezone.utc)

        # Permanently earn 100% (including Platinum) BEFORE starting Replay Run
        record_imported_achievements(
            conn,
            game_id=gid,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
            items=[
                ImportedAchievement(key="BOSS_1", title="The Bear and the Wolf", description=None, achieved=True, unlocked_at=t_old(), grade="gold"),
                ImportedAchievement(key="PLAT", title="The Bear and the Wolf Platinum", description=None, achieved=True, unlocked_at=t_old(), grade="platinum"),
            ],
            clock=t_old,
        )

        # Start a fresh Replay Run at t_run
        run = start_game_run(conn, gid, name="NG+ Run", clock=t_run)
        assert run.unlocked_ids == ()

        # 1. Safeguard: re-saving original 100% boolean save at t_later MUST NOT spill old flags into Replay Run!
        spilled = record_active_run_unlocks_by_keys(
            conn,
            gid,
            [("BOSS_1", "2026-06-01T10:30:00.000Z")],
            has_per_item_timestamps=False,
            clock=t_later,
        )
        assert spilled == 0
        assert list_game_runs(conn, gid)[0].unlocked_ids == ()

        # 2. Fresh save observed empty first (flag absent -> reset), then earned later -> DOES unlock + auto-Platinum!
        assert record_active_run_unlocks_by_keys(
            conn,
            gid,
            [],
            has_per_item_timestamps=False,
            clock=t_later,
        ) == 0
        fresh_added = record_active_run_unlocks_by_keys(
            conn,
            gid,
            [("BOSS_1", "2026-06-01T10:35:00.000Z")],
            has_per_item_timestamps=False,
            clock=t_later,
        )
        assert fresh_added == 1
        # BOSS_1 + auto-awarded Replay Platinum!
        assert len(list_game_runs(conn, gid)[0].unlocked_ids) == 2

        # 3. Screen Watcher on a 100% Platinum game with a new Replay Run DOES re-unlock live via OCR!
        run2 = start_game_run(conn, gid, name="Remote Play Run", clock=t_later)
        assert run2.unlocked_ids == ()
        worker = _FakeOcrWorker([{"top_right": "Trophy Earned: The Bear and the Wolf"}])
        watcher = LiveScreenWatcher(data_dir=tmp_path, worker=worker, poll_interval_seconds=0.0)
        hits = watcher.poll(conn, active_game_ids=[gid], enabled=True, clock=t_later)
        assert len(hits) == 1
        assert len(list_game_runs(conn, gid)[0].unlocked_ids) == 2  # BOSS_1 + auto-Platinum
    finally:
        conn.close()
