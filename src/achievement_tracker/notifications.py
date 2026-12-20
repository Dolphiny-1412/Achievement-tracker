"""Desktop achievement unlock popup notifications (Windows 10/11 native toast).

Design & security:
* Zero third-party dependencies — works in both `.venv` and the standalone
  embedded-Python Portable USB bundle.
* **No command injection:** toast XML is strictly XML-escaped via
  ``xml.sax.saxutils.escape``, UTF-8 base64-encoded, and passed to PowerShell
  via an environment variable (never interpolated into PowerShell source code).
* **Non-blocking:** dispatches in a daemon worker thread with a short timeout
  and burst cap (max 5 popups per poll batch) so a bulk import never floods
  the desktop or stalls session monitoring.
"""

from __future__ import annotations

import base64
import io
import math
import os
import re
import sqlite3
import struct
import subprocess
import sys
import threading
import wave
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Protocol, Sequence
from xml.sax.saxutils import escape as xml_escape

from .icons import is_safe_cached_relpath
from .settings import load_user_settings

MAX_BURST_NOTIFICATIONS = 5
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_WIN_PS_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

_SOURCE_LABELS = {
    "tracker_auto": "Tracker Auto",
    "game_connector": "Game Connector",
    "tracker_manual": "Manual",
    "platform_import": "Official Import",
    "emulator": "Emulator",
    "community": "Community",
}

# Fixed PowerShell snippet: reads base64 XML from env var only, never accepts
# interpolated user text.
_PS_TOAST_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$raw = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($env:ACH_TRACKER_TOAST_XML_B64)); "
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    "$xml.LoadXml($raw); "
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
    f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_WIN_PS_APP_ID}').Show($toast)"
)


@dataclass(frozen=True)
class UnlockNotification:
    title: str
    game_name: str | None = None
    description: str | None = None
    source: str = "tracker_auto"
    grade: str | None = None
    icon_file: Path | None = None


class Notifier(Protocol):
    def notify(self, item: UnlockNotification) -> bool: ...


class FakeNotifier:
    """In-memory notifier for deterministic unit tests."""

    def __init__(self) -> None:
        self.sent: list[UnlockNotification] = []

    def notify(self, item: UnlockNotification) -> bool:
        self.sent.append(item)
        return True


def _clean_text(text: str | None, *, limit: int = 160) -> str:
    if not text:
        return ""
    stripped = _CTRL_RE.sub("", str(text)).strip()
    if len(stripped) > limit:
        return stripped[: limit - 1].rstrip() + "…"
    return stripped


# Pure-stdlib tiered trophy chime synthesis (Bronze / Silver / Gold / Platinum / Standard)
_SAMPLE_RATE = 22050
_CHIME_PATTERNS: dict[str, tuple[tuple[float, float, float, float], ...]] = {
    # Each tuple: (start_sec, duration_sec, freq_hz, volume)
    "standard": (
        (0.00, 0.14, 523.25, 0.28),  # C5
        (0.11, 0.24, 783.99, 0.30),  # G5
    ),
    "bronze": (
        (0.00, 0.16, 587.33, 0.28),  # D5
        (0.13, 0.28, 880.00, 0.30),  # A5
    ),
    "silver": (
        (0.00, 0.14, 659.25, 0.26),  # E5
        (0.10, 0.15, 830.61, 0.28),  # G#5
        (0.20, 0.32, 987.77, 0.32),  # B5
    ),
    "gold": (
        (0.00, 0.14, 698.46, 0.26),  # F5
        (0.09, 0.15, 880.00, 0.28),  # A5
        (0.18, 0.18, 1046.50, 0.30),  # C6
        (0.28, 0.42, 1396.91, 0.34),  # F6
    ),
    "platinum": (
        (0.00, 0.15, 523.25, 0.25),   # C5
        (0.09, 0.15, 659.25, 0.26),   # E5
        (0.18, 0.16, 783.99, 0.28),   # G5
        (0.27, 0.20, 1046.50, 0.30),  # C6
        (0.38, 0.22, 1318.51, 0.30),  # E6
        (0.49, 0.65, 1567.98, 0.34),  # G6 shimmer
        (0.49, 0.65, 1046.50, 0.22),  # C6 harmonic bed
        (0.49, 0.65, 783.99, 0.18),   # G5 harmonic bed
    ),
}


@lru_cache(maxsize=8)
def synthesize_trophy_chime_wav(grade: str | None) -> bytes:
    """Synthesize a clean 16-bit mono PCM WAV chime for the given trophy grade."""
    key = (grade or "").strip().lower()
    notes = _CHIME_PATTERNS.get(key, _CHIME_PATTERNS["standard"])
    total_sec = max(st + dur for st, dur, _, _ in notes) + 0.04
    total_samples = int(_SAMPLE_RATE * total_sec)
    mix = [0.0] * total_samples
    two_pi = 2.0 * math.pi
    for start_s, dur_s, freq, vol in notes:
        i0 = int(start_s * _SAMPLE_RATE)
        n_samp = int(dur_s * _SAMPLE_RATE)
        attack = max(1, int(0.012 * _SAMPLE_RATE))
        for j in range(n_samp):
            idx = i0 + j
            if idx >= total_samples:
                break
            t = j / _SAMPLE_RATE
            env = (j / attack) if j < attack else math.exp(-4.2 * (j - attack) / max(1, n_samp))
            # Gentle fundamental + soft 2nd harmonic for bell/chime warmth
            sig = math.sin(two_pi * freq * t) + 0.25 * math.sin(two_pi * freq * 2.0 * t)
            mix[idx] += sig * vol * env

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_SAMPLE_RATE)
        pcm = bytearray()
        for sample in mix:
            clamped = max(-0.95, min(0.95, sample))
            pcm.extend(struct.pack("<h", int(clamped * 32767)))
        wf.writeframes(bytes(pcm))
    return buf.getvalue()


def play_trophy_chime(grade: str | None, *, sound_enabled: bool = True) -> bool:
    """Play the native tiered trophy chime on Windows via stdlib ``winsound`` (non-blocking)."""
    if not sound_enabled or sys.platform != "win32" or "PYTEST_CURRENT_TEST" in os.environ:
        return False
    try:
        import winsound  # type: ignore[import-not-found]

        wav_data = synthesize_trophy_chime_wav(grade)
        winsound.PlaySound(wav_data, winsound.SND_MEMORY | winsound.SND_ASYNC)
        return True
    except (ImportError, OSError, RuntimeError):
        return False


def build_toast_xml(item: UnlockNotification, *, silent_audio: bool = False) -> str:
    """Build strictly escaped Windows ToastNotification XML for one unlock."""
    grade = (item.grade or "").strip().lower()
    if grade in ("platinum", "gold", "silver", "bronze"):
        header = f"{grade.title()} Trophy Unlocked"
    else:
        header = "Achievement Unlocked"

    title = _clean_text(item.title, limit=100) or "Achievement Unlocked"
    game = _clean_text(item.game_name or "Global", limit=80)
    src = _SOURCE_LABELS.get(item.source, item.source or "Tracker")
    subtitle = f"{game} · {src}"
    desc = _clean_text(item.description, limit=140)

    logo_xml = ""
    if item.icon_file is not None:
        try:
            resolved = item.icon_file.resolve()
            if resolved.is_file():
                uri = xml_escape(resolved.as_uri(), {'"': "&quot;", "'": "&apos;"})
                logo_xml = f'<image placement="appLogoOverride" src="{uri}"/>'
        except OSError:
            logo_xml = ""

    lines = [
        f"<text>{xml_escape(header)}</text>",
        f"<text>{xml_escape(title)}</text>",
        f"<text>{xml_escape(subtitle)}</text>",
    ]
    if desc:
        lines.append(f"<text>{xml_escape(desc)}</text>")

    audio_tag = (
        '<audio silent="true"/>'
        if silent_audio
        else '<audio src="ms-winsoundevent:Notification.Achievement"/>'
    )
    return (
        '<toast duration="short">'
        "<visual><binding template=\"ToastGeneric\">"
        f"{logo_xml}{''.join(lines)}"
        "</binding></visual>"
        f"{audio_tag}"
        "</toast>"
    )


class WindowsToastNotifier:
    """Show native Windows 10/11 desktop toast popups + tiered trophy chimes without third-party packages."""

    def __init__(
        self,
        *,
        async_dispatch: bool = True,
        timeout: float = 5.0,
        data_dir: Path | None = None,
        play_chime: bool = True,
    ) -> None:
        self._async = async_dispatch
        self._timeout = timeout
        self._data_dir = data_dir
        self._play_chime = play_chime

    def _sound_is_enabled(self) -> bool:
        if not self._play_chime:
            return False
        if self._data_dir is None:
            return True
        try:
            return bool(load_user_settings(self._data_dir).get("sound_enabled", True))
        except OSError:
            return True

    def _send_sync(self, xml_payload: str, grade: str | None, chime_enabled: bool) -> bool:
        if sys.platform != "win32":
            return False
        if chime_enabled:
            play_trophy_chime(grade, sound_enabled=True)
        env = dict(os.environ)
        env["ACH_TRACKER_TOAST_XML_B64"] = base64.b64encode(xml_payload.encode("utf-8")).decode("ascii")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _PS_TOAST_SCRIPT],
                env=env,
                capture_output=True,
                timeout=self._timeout,
                creationflags=flags,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def notify(self, item: UnlockNotification) -> bool:
        if sys.platform != "win32":
            return False
        chime_on = self._sound_is_enabled()
        xml_payload = build_toast_xml(item, silent_audio=chime_on)
        if not self._async:
            return self._send_sync(xml_payload, item.grade, chime_on)
        t = threading.Thread(target=self._send_sync, args=(xml_payload, item.grade, chime_on), daemon=True)
        t.start()
        return True


def default_notifier(*, data_dir: Path | None = None) -> Notifier | None:
    if sys.platform == "win32" and "PYTEST_CURRENT_TEST" not in os.environ:
        return WindowsToastNotifier(async_dispatch=True, data_dir=data_dir)
    return None


def fetch_new_unlock_notifications(
    conn: sqlite3.Connection,
    *,
    since_iso: str,
    cache_root: Path | None = None,
    limit: int = MAX_BURST_NOTIFICATIONS,
) -> tuple[list[UnlockNotification], str]:
    """Read unlocks recorded strictly after ``since_iso`` and return ``(items, new_cursor)``."""
    rows = conn.execute(
        """
        SELECT a.title, a.description, a.source, a.grade, a.icon_path,
               g.name AS game_name, u.recorded_at
        FROM achievement_unlocks u
        JOIN achievements a ON a.id = u.achievement_id
        LEFT JOIN games g ON g.id = a.game_id
        WHERE u.recorded_at > ?
        ORDER BY u.recorded_at ASC, a.id ASC
        """,
        (since_iso,),
    ).fetchall()
    if not rows:
        return [], since_iso

    new_cursor = str(rows[-1]["recorded_at"])
    items: list[UnlockNotification] = []
    for r in rows[:limit]:
        icon_file: Path | None = None
        rel = r["icon_path"]
        if cache_root is not None and rel and is_safe_cached_relpath(rel):
            cand = cache_root / rel
            if cand.is_file():
                icon_file = cand
        items.append(
            UnlockNotification(
                title=str(r["title"]),
                game_name=str(r["game_name"]) if r["game_name"] else None,
                description=str(r["description"]) if r["description"] else None,
                source=str(r["source"]),
                grade=str(r["grade"]) if r["grade"] else None,
                icon_file=icon_file,
            )
        )
    return items, new_cursor


def dispatch_unlock_notifications(
    conn: sqlite3.Connection,
    *,
    since_iso: str,
    notifier: Notifier | None,
    cache_root: Path | None = None,
    limit: int = MAX_BURST_NOTIFICATIONS,
) -> tuple[int, str]:
    """Fetch unlocks after ``since_iso``, send up to ``limit`` popups, return ``(sent_count, new_cursor)``."""
    items, cursor = fetch_new_unlock_notifications(
        conn, since_iso=since_iso, cache_root=cache_root, limit=limit
    )
    if notifier is None or not items:
        return 0, cursor
    sent = 0
    for item in items:
        if notifier.notify(item):
            sent += 1
    return sent, cursor
