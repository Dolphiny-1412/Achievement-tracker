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
import os
import re
import sqlite3
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence
from xml.sax.saxutils import escape as xml_escape

from .icons import is_safe_cached_relpath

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


def build_toast_xml(item: UnlockNotification) -> str:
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

    return (
        '<toast duration="short">'
        "<visual><binding template=\"ToastGeneric\">"
        f"{logo_xml}{''.join(lines)}"
        "</binding></visual>"
        '<audio src="ms-winsoundevent:Notification.Achievement"/>'
        "</toast>"
    )


class WindowsToastNotifier:
    """Show native Windows 10/11 desktop toast popups without third-party packages."""

    def __init__(self, *, async_dispatch: bool = True, timeout: float = 5.0) -> None:
        self._async = async_dispatch
        self._timeout = timeout

    def _send_sync(self, xml_payload: str) -> bool:
        if sys.platform != "win32":
            return False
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
        xml_payload = build_toast_xml(item)
        if not self._async:
            return self._send_sync(xml_payload)
        t = threading.Thread(target=self._send_sync, args=(xml_payload,), daemon=True)
        t.start()
        return True


def default_notifier() -> Notifier | None:
    if sys.platform == "win32" and "PYTEST_CURRENT_TEST" not in os.environ:
        return WindowsToastNotifier(async_dispatch=True)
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
