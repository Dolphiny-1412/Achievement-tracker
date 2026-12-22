from __future__ import annotations

import threading
import xml.etree.ElementTree as ET
from pathlib import Path

from achievement_tracker import cli
from achievement_tracker.db import open_database
from achievement_tracker.notifications import (
    FakeNotifier,
    UnlockNotification,
    build_toast_xml,
    dispatch_unlock_notifications,
)
from achievement_tracker.processes import FakeProcessProvider, ProcessInfo
from achievement_tracker.registry import add_executable, add_game
from achievement_tracker.timeutil import to_iso, utc_now
from achievement_tracker.unlocks import record_manual_achievement


def test_build_toast_xml_escapes_special_chars_and_includes_icon(tmp_path: Path) -> None:
    icon = tmp_path / "icon.png"
    icon.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    xml_str = build_toast_xml(
        UnlockNotification(
            title='Slayer <of> "Ash" & Flame',
            game_name="Bloodborne's Dream",
            description="Defeat the <boss> & escape",
            source="emulator",
            grade="platinum",
            icon_file=icon,
        )
    )
    root = ET.fromstring(xml_str)
    texts = [el.text for el in root.findall(".//text")]
    assert texts[0] == "Platinum Trophy Unlocked"
    assert texts[1] == 'Slayer <of> "Ash" & Flame'
    assert "Bloodborne's Dream" in (texts[2] or "")
    assert "Emulator" in (texts[2] or "")
    img = root.find(".//image")
    assert img is not None and img.attrib.get("src", "").startswith("file:///")


def test_dispatch_unlock_notifications_caps_burst_and_advances_cursor(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    try:
        gid = add_game(conn, "Hollow Garden")
        cursor = "2000-01-01T00:00:00.000Z"
        for i in range(8):
            record_manual_achievement(conn, game_id=gid, key=f"k{i}", title=f"Milestone {i}")
        fake = FakeNotifier()
        sent, new_cursor = dispatch_unlock_notifications(
            conn, since_iso=cursor, notifier=fake, limit=5
        )
        assert sent == 5
        assert len(fake.sent) == 5
        assert new_cursor > cursor

        # Second call with updated cursor sends zero duplicates
        sent2, _ = dispatch_unlock_notifications(
            conn, since_iso=new_cursor, notifier=fake, limit=5
        )
        assert sent2 == 0
    finally:
        conn.close()


def test_run_monitor_dispatches_unlock_notifications_for_new_unlocks(tmp_path: Path) -> None:
    from achievement_tracker.rules import load_default_rules

    db_path = tmp_path / "tracker.db"
    conn = open_database(db_path)
    gid = add_game(conn, "Starfall Outpost")
    add_executable(conn, gid, process_name="Starfall.exe")
    conn.close()

    # By default (no --rules supplied), starter trial milestones do NOT unlock automatically.
    fake_default = FakeNotifier()
    provider = FakeProcessProvider(
        [ProcessInfo(pid=77, name="Starfall.exe", exe_path=None, create_time=50.0)]
    )
    cli.run_monitor(
        db_path,
        provider,
        interval=0.05,
        grace=10.0,
        stop=threading.Event(),
        once=True,
        sync_steam_on_exit=False,
        enable_watchers=False,
        notifier=fake_default,
    )
    assert fake_default.sent == []

    # When explicit rules are passed, notifications dispatch cleanly.
    db_path2 = tmp_path / "tracker_rules.db"
    conn2 = open_database(db_path2)
    gid2 = add_game(conn2, "Starfall Outpost")
    add_executable(conn2, gid2, process_name="Starfall.exe")
    conn2.close()
    fake = FakeNotifier()
    cli.run_monitor(
        db_path2,
        provider,
        interval=0.05,
        grace=10.0,
        stop=threading.Event(),
        once=True,
        rules=load_default_rules(),
        sync_steam_on_exit=False,
        enable_watchers=False,
        notifier=fake,
    )
    titles = {n.title for n in fake.sent}
    assert "First Launch" in titles
    assert "Press Start" in titles


def test_tiered_trophy_chime_wav_synthesis_and_silent_toast_xml() -> None:
    from achievement_tracker.notifications import synthesize_trophy_chime_wav

    bronze_wav = synthesize_trophy_chime_wav("bronze")
    silver_wav = synthesize_trophy_chime_wav("silver")
    gold_wav = synthesize_trophy_chime_wav("gold")
    plat_wav = synthesize_trophy_chime_wav("platinum")

    for wav_bytes in (bronze_wav, silver_wav, gold_wav, plat_wav):
        assert wav_bytes[:4] == b"RIFF"
        assert wav_bytes[8:12] == b"WAVE"
        assert len(wav_bytes) > 4000
    # Platinum fanfare is noticeably longer/richer than Bronze chime
    assert len(plat_wav) > len(gold_wav) > len(bronze_wav)

    xml_silent = build_toast_xml(
        UnlockNotification(title="Platinum!", game_name="Bloodborne", grade="platinum"),
        silent_audio=True,
    )
    root = ET.fromstring(xml_silent)
    audio = root.find(".//audio")
    assert audio is not None and audio.attrib.get("silent") == "true"


def test_overlay_screen_positions_and_notification_mode_settings(tmp_path: Path) -> None:
    from achievement_tracker.notifications import WindowsOverlayNotifier, _compute_overlay_origin
    from achievement_tracker.settings import load_user_settings, save_user_settings

    # Verify all 4 screen corners inside a 1920x1040 work area (40px taskbar at bottom)
    assert _compute_overlay_origin(0, 0, 1920, 1040, 400, 100, "bottom-right") == (1500, 920)
    assert _compute_overlay_origin(0, 0, 1920, 1040, 400, 100, "bottom-left") == (20, 920)
    assert _compute_overlay_origin(0, 0, 1920, 1040, 400, 100, "top-right") == (1500, 20)
    assert _compute_overlay_origin(0, 0, 1920, 1040, 400, 100, "top-left") == (20, 20)

    # Defaults to desktop overlay in bottom-right
    s0 = load_user_settings(tmp_path)
    assert s0.notification_mode == "desktop"
    assert s0.notification_position == "bottom-right"

    # Switching to web mode suppresses async desktop notifications cleanly
    s1 = save_user_settings(
        tmp_path, {"notification_mode": "web", "notification_position": "top-left"}
    )
    assert s1.notification_mode == "web"
    assert s1.notification_position == "top-left"
    notifier = WindowsOverlayNotifier(async_dispatch=True, data_dir=tmp_path)
    assert notifier.notify(UnlockNotification(title="Test", game_name="Game", grade="gold")) is False
