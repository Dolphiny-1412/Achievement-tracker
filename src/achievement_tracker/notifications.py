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
import ctypes
from ctypes import wintypes
import io
import math
import os
import queue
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
        (0.00, 0.16, 523.25, 0.48),  # C5
        (0.11, 0.28, 783.99, 0.52),  # G5
    ),
    "bronze": (
        (0.00, 0.18, 587.33, 0.48),  # D5
        (0.13, 0.34, 880.00, 0.54),  # A5
    ),
    "silver": (
        (0.00, 0.16, 659.25, 0.45),  # E5
        (0.10, 0.18, 830.61, 0.48),  # G#5
        (0.20, 0.38, 987.77, 0.55),  # B5
    ),
    "gold": (
        (0.00, 0.16, 698.46, 0.45),   # F5
        (0.09, 0.18, 880.00, 0.48),   # A5
        (0.18, 0.22, 1046.50, 0.52),  # C6
        (0.28, 0.48, 1396.91, 0.56),  # F6
    ),
    "platinum": (
        (0.00, 0.18, 523.25, 0.42),   # C5
        (0.09, 0.18, 659.25, 0.44),   # E5
        (0.18, 0.20, 783.99, 0.46),   # G5
        (0.27, 0.24, 1046.50, 0.50),  # C6
        (0.38, 0.26, 1318.51, 0.50),  # E6
        (0.49, 0.78, 1567.98, 0.54),  # G6 shimmer
        (0.49, 0.78, 1046.50, 0.34),  # C6 harmonic bed
        (0.49, 0.78, 783.99, 0.28),   # G5 harmonic bed
    ),
}


# Distinct chime packs (each supports standard/bronze/silver/gold/platinum)
_PACK_WAVEFORM: dict[str, str] = {
    "classic": "bell",
    "playstation": "crystal",
    "xbox": "warm",
    "retro": "square",
    "soft": "sine",
}
_PACK_PATTERNS: dict[str, dict[str, tuple[tuple[float, float, float, float], ...]]] = {
    "classic": _CHIME_PATTERNS,
    "playstation": {
        # Crisp bright high crystal ding / rising harmonic shimmer
        "standard": ((0.00, 0.14, 1046.50, 0.42), (0.07, 0.40, 1567.98, 0.50)),
        "bronze": ((0.00, 0.14, 1046.50, 0.44), (0.07, 0.42, 1567.98, 0.52)),
        "silver": ((0.00, 0.12, 1046.50, 0.42), (0.07, 0.16, 1318.51, 0.46), (0.14, 0.45, 1975.53, 0.52)),
        "gold": ((0.00, 0.12, 1174.66, 0.42), (0.07, 0.16, 1479.98, 0.46), (0.14, 0.18, 1760.00, 0.50), (0.22, 0.52, 2349.32, 0.52)),
        "platinum": (
            (0.00, 0.14, 1046.50, 0.40),
            (0.06, 0.16, 1318.51, 0.42),
            (0.12, 0.18, 1567.98, 0.44),
            (0.18, 0.22, 2093.00, 0.48),
            (0.28, 0.72, 2637.02, 0.48),
            (0.28, 0.72, 2093.00, 0.34),
            (0.28, 0.72, 1567.98, 0.26),
        ),
    },
    "xbox": {
        # Warm, round pop-chime inspired by classic console achievement pops
        "standard": ((0.00, 0.12, 440.00, 0.48), (0.09, 0.28, 659.25, 0.54)),
        "bronze": ((0.00, 0.11, 440.00, 0.48), (0.08, 0.14, 554.37, 0.50), (0.15, 0.32, 659.25, 0.54)),
        "silver": ((0.00, 0.11, 493.88, 0.46), (0.08, 0.14, 622.25, 0.48), (0.15, 0.38, 739.99, 0.54)),
        "gold": ((0.00, 0.11, 523.25, 0.46), (0.08, 0.14, 659.25, 0.48), (0.16, 0.18, 783.99, 0.50), (0.24, 0.46, 1046.50, 0.56)),
        "platinum": (
            (0.00, 0.14, 392.00, 0.42),
            (0.08, 0.16, 523.25, 0.46),
            (0.16, 0.18, 659.25, 0.48),
            (0.24, 0.22, 783.99, 0.50),
            (0.34, 0.75, 1046.50, 0.54),
            (0.34, 0.75, 523.25, 0.36),
        ),
    },
    "retro": {
        # Crisp 8-bit chiptune arpeggios
        "standard": ((0.00, 0.08, 523.25, 0.36), (0.08, 0.08, 659.25, 0.36), (0.16, 0.18, 783.99, 0.38)),
        "bronze": ((0.00, 0.07, 523.25, 0.36), (0.07, 0.07, 659.25, 0.36), (0.14, 0.20, 783.99, 0.38)),
        "silver": ((0.00, 0.07, 587.33, 0.36), (0.07, 0.07, 739.99, 0.36), (0.14, 0.07, 880.00, 0.36), (0.21, 0.22, 1174.66, 0.38)),
        "gold": ((0.00, 0.06, 659.25, 0.36), (0.06, 0.06, 783.99, 0.36), (0.12, 0.06, 1046.50, 0.36), (0.18, 0.06, 1318.51, 0.36), (0.24, 0.26, 1567.98, 0.38)),
        "platinum": (
            (0.00, 0.06, 523.25, 0.34),
            (0.06, 0.06, 659.25, 0.34),
            (0.12, 0.06, 783.99, 0.34),
            (0.18, 0.06, 1046.50, 0.34),
            (0.24, 0.06, 1318.51, 0.34),
            (0.30, 0.06, 1567.98, 0.34),
            (0.36, 0.42, 2093.00, 0.38),
        ),
    },
    "soft": {
        # Gentle low-volume minimal sine chimes
        "standard": ((0.00, 0.22, 440.00, 0.28), (0.14, 0.34, 587.33, 0.30)),
        "bronze": ((0.00, 0.22, 440.00, 0.28), (0.14, 0.36, 587.33, 0.30)),
        "silver": ((0.00, 0.20, 493.88, 0.28), (0.12, 0.24, 659.25, 0.30), (0.24, 0.40, 783.99, 0.32)),
        "gold": ((0.00, 0.20, 523.25, 0.28), (0.12, 0.24, 659.25, 0.30), (0.24, 0.46, 880.00, 0.32)),
        "platinum": (
            (0.00, 0.24, 440.00, 0.26),
            (0.12, 0.26, 554.37, 0.28),
            (0.24, 0.28, 659.25, 0.28),
            (0.36, 0.68, 880.00, 0.32),
        ),
    },
}


@lru_cache(maxsize=64)
def synthesize_trophy_chime_wav(
    grade: str | None, pack: str = "classic", volume: int = 75
) -> bytes:
    """Synthesize a clean 16-bit mono PCM WAV chime for the given trophy grade, pack & volume (0-100)."""
    pack_key = (pack or "classic").strip().lower()
    if pack_key not in _PACK_PATTERNS:
        pack_key = "classic"
    clamped_vol = max(0, min(100, int(volume)))
    gain_scale = (clamped_vol / 100.0) ** 1.4 if clamped_vol > 0 else 0.0
    patterns = _PACK_PATTERNS[pack_key]
    wave_mode = _PACK_WAVEFORM.get(pack_key, "bell")
    key = (grade or "").strip().lower()
    notes = patterns.get(key, patterns["standard"])
    total_sec = max(st + dur for st, dur, _, _ in notes) + 0.04
    total_samples = int(_SAMPLE_RATE * total_sec)
    mix = [0.0] * total_samples
    two_pi = 2.0 * math.pi
    for start_s, dur_s, freq, vol in notes:
        i0 = int(start_s * _SAMPLE_RATE)
        n_samp = int(dur_s * _SAMPLE_RATE)
        attack = max(1, int((0.004 if wave_mode == "square" else 0.012) * _SAMPLE_RATE))
        decay = 2.2 if wave_mode == "sine" else (4.2 if wave_mode == "crystal" else 3.0)
        for j in range(n_samp):
            idx = i0 + j
            if idx >= total_samples:
                break
            t = j / _SAMPLE_RATE
            env = (j / attack) if j < attack else math.exp(-decay * (j - attack) / max(1, n_samp))
            if wave_mode == "square":
                s = math.sin(two_pi * freq * t)
                sig = (0.75 if s >= 0 else -0.75) + 0.25 * math.sin(two_pi * freq * 2.0 * t)
            elif wave_mode == "crystal":
                sig = (
                    math.sin(two_pi * freq * t)
                    + 0.35 * math.sin(two_pi * freq * 2.0 * t)
                    + 0.15 * math.sin(two_pi * freq * 3.0 * t)
                )
            elif wave_mode == "warm":
                sig = math.sin(two_pi * freq * t) + 0.18 * math.sin(two_pi * freq * 0.5 * t)
            elif wave_mode == "sine":
                sig = math.sin(two_pi * freq * t)
            else:
                sig = math.sin(two_pi * freq * t) + 0.25 * math.sin(two_pi * freq * 2.0 * t)
            mix[idx] += sig * vol * env * gain_scale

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


MAX_CUSTOM_WAV_BYTES = 2 * 1024 * 1024
VALID_CUSTOM_SOUND_SLOTS = frozenset({"unlock", "platinum"})


def custom_sound_path(data_dir: Path, slot: str) -> Path:
    s = (slot or "").strip().lower()
    if s not in VALID_CUSTOM_SOUND_SLOTS:
        raise ValueError(f"sound slot must be one of {sorted(VALID_CUSTOM_SOUND_SLOTS)}")
    return Path(data_dir) / "sounds" / f"custom_{s}.wav"


def validate_custom_wav_bytes(raw: bytes) -> bytes:
    """Strictly validate a user-uploaded PCM .wav file (<= 2 MiB, RIFF/WAVE)."""
    if not raw:
        raise ValueError("WAV file is empty")
    if len(raw) > MAX_CUSTOM_WAV_BYTES:
        raise ValueError("WAV file must be 2 MB or smaller")
    if not (raw.startswith(b"RIFF") and raw[8:12] == b"WAVE"):
        raise ValueError("file must be a valid .wav (RIFF/WAVE) audio file")
    try:
        with wave.open(io.BytesIO(raw), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            fr = wf.getframerate()
            nf = wf.getnframes()
            if ch not in (1, 2) or sw not in (1, 2) or fr < 8000 or fr > 96000 or nf <= 0:
                raise ValueError("WAV must be 8-bit or 16-bit PCM mono/stereo (8–96 kHz)")
            if (nf / fr) > 15.0:
                raise ValueError("custom unlock sound must be 15 seconds or shorter")
    except wave.Error as exc:
        raise ValueError(f"invalid WAV file: {exc}") from exc
    return raw


def save_custom_sound(data_dir: Path, slot: str, raw: bytes) -> Path:
    """Validate and save a custom .wav file into ``<data_dir>/sounds/``."""
    clean = validate_custom_wav_bytes(raw)
    dest = custom_sound_path(data_dir, slot)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".wav.tmp")
    tmp.write_bytes(clean)
    os.replace(tmp, dest)
    return dest


def clear_custom_sound(data_dir: Path, slot: str) -> bool:
    dest = custom_sound_path(data_dir, slot)
    if dest.is_file():
        dest.unlink(missing_ok=True)
        return True
    return False


def custom_sound_status(data_dir: Path | None) -> dict[str, bool]:
    if data_dir is None:
        return {"unlock": False, "platinum": False}
    return {
        "unlock": custom_sound_path(data_dir, "unlock").is_file(),
        "platinum": custom_sound_path(data_dir, "platinum").is_file(),
    }


def scale_wav_volume(raw: bytes, volume: int) -> bytes:
    """Scale 16-bit (or 8-bit) PCM WAV samples by perceptual volume (0..100)."""
    clamped = max(0, min(100, int(volume)))
    if clamped >= 100:
        return raw
    gain = (clamped / 100.0) ** 1.4 if clamped > 0 else 0.0
    try:
        with wave.open(io.BytesIO(raw), "rb") as rf:
            params = rf.getparams()
            frames = rf.readframes(params.nframes)
        if params.sampwidth == 2:
            count = len(frames) // 2
            samples = struct.unpack(f"<{count}h", frames)
            scaled = struct.pack(
                f"<{count}h",
                *(max(-32767, min(32767, int(s * gain))) for s in samples),
            )
        elif params.sampwidth == 1:
            scaled = bytes(
                max(0, min(255, int(128 + (b - 128) * gain))) for b in frames
            )
        else:
            return raw
        out = io.BytesIO()
        with wave.open(out, "wb") as wf:
            wf.setparams(params)
            wf.writeframes(scaled)
        return out.getvalue()
    except (wave.Error, struct.error):
        return raw


def play_trophy_chime(
    grade: str | None,
    *,
    sound_enabled: bool = True,
    sound_pack: str = "classic",
    sound_volume: int = 75,
    data_dir: Path | None = None,
    blocking: bool = False,
) -> bool:
    """Play the native tiered trophy chime (or user custom .wav) on Windows via stdlib ``winsound``."""
    vol = max(0, min(100, int(sound_volume)))
    if not sound_enabled or vol <= 0 or sys.platform != "win32" or "PYTEST_CURRENT_TEST" in os.environ:
        return False
    try:
        import winsound  # type: ignore[import-not-found]

        wav_data: bytes | None = None
        if data_dir is not None:
            g_low = (grade or "").strip().lower()
            slot = "platinum" if g_low == "platinum" else "unlock"
            cand = custom_sound_path(data_dir, slot)
            if not cand.is_file() and slot == "platinum":
                cand = custom_sound_path(data_dir, "unlock")
            if cand.is_file():
                try:
                    wav_data = scale_wav_volume(cand.read_bytes(), vol)
                except OSError:
                    wav_data = None
        if wav_data is None:
            wav_data = synthesize_trophy_chime_wav(grade, pack=sound_pack, volume=vol)
        if blocking:
            winsound.PlaySound(wav_data, winsound.SND_MEMORY)
            return True

        def _play() -> None:
            try:
                winsound.PlaySound(wav_data, winsound.SND_MEMORY)
            except (OSError, RuntimeError):
                pass

        threading.Thread(target=_play, daemon=True).start()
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
            return bool(load_user_settings(self._data_dir).sound_enabled)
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


def _rgb(r: int, g: int, b: int) -> int:
    """Pack RGB into a Win32 COLORREF (0x00BBGGRR)."""
    return (r & 0xFF) | ((g & 0xFF) << 8) | ((b & 0xFF) << 16)


_TIER_STYLE: dict[str, tuple[int, int, int, str, str]] = {
    # grade -> (bg_colorref, accent_colorref, inner_accent, crest_glyph, header_text)
    "platinum": (_rgb(12, 20, 44), _rgb(56, 189, 248), _rgb(167, 139, 250), "★", "★ PLATINUM TROPHY UNLOCKED ★"),
    "gold": (_rgb(22, 20, 14), _rgb(251, 191, 36), _rgb(245, 158, 11), "G", "GOLD TROPHY UNLOCKED"),
    "silver": (_rgb(18, 23, 34), _rgb(203, 213, 225), _rgb(148, 163, 184), "S", "SILVER TROPHY UNLOCKED"),
    "bronze": (_rgb(24, 18, 14), _rgb(217, 119, 6), _rgb(180, 83, 9), "B", "BRONZE TROPHY UNLOCKED"),
    "standard": (_rgb(15, 23, 42), _rgb(79, 163, 255), _rgb(59, 130, 246), "✓", "ACHIEVEMENT UNLOCKED"),
}


def _draw_gdiplus_image(hdc: int, icon_path: Path, x: int, y: int, w: int, h: int) -> bool:
    """Draw a PNG/JPEG/GIF icon onto a Win32 HDC via built-in ``gdiplus.dll`` (zero third-party deps)."""
    if sys.platform != "win32":
        return False
    try:
        resolved = icon_path.resolve()
        if not resolved.is_file():
            return False
    except OSError:
        return False

    class GdiplusStartupInput(ctypes.Structure):
        _fields_ = [
            ("GdiplusVersion", wintypes.UINT),
            ("DebugEventCallback", ctypes.c_void_p),
            ("SuppressBackgroundThread", wintypes.BOOL),
            ("SuppressExternalCodecs", wintypes.BOOL),
        ]

    try:
        gdip = ctypes.windll.gdiplus
    except OSError:
        return False

    gdip.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(GdiplusStartupInput), ctypes.c_void_p]
    gdip.GdiplusStartup.restype = ctypes.c_int
    gdip.GdiplusShutdown.argtypes = [ctypes.c_size_t]
    gdip.GdiplusShutdown.restype = None
    gdip.GdipCreateFromHDC.argtypes = [wintypes.HDC, ctypes.POINTER(ctypes.c_void_p)]
    gdip.GdipCreateFromHDC.restype = ctypes.c_int
    gdip.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
    gdip.GdipDeleteGraphics.restype = ctypes.c_int
    gdip.GdipSetInterpolationMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdip.GdipSetInterpolationMode.restype = ctypes.c_int
    gdip.GdipLoadImageFromFile.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    gdip.GdipLoadImageFromFile.restype = ctypes.c_int
    gdip.GdipDisposeImage.argtypes = [ctypes.c_void_p]
    gdip.GdipDisposeImage.restype = ctypes.c_int
    gdip.GdipDrawImageRectI.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdip.GdipDrawImageRectI.restype = ctypes.c_int

    token = ctypes.c_size_t(0)
    startup = GdiplusStartupInput(1, None, False, False)
    if gdip.GdiplusStartup(ctypes.byref(token), ctypes.byref(startup), None) != 0:
        return False
    graphics = ctypes.c_void_p(0)
    image = ctypes.c_void_p(0)
    try:
        if gdip.GdipCreateFromHDC(hdc, ctypes.byref(graphics)) != 0 or not graphics.value:
            return False
        # InterpolationModeHighQualityBicubic = 7
        gdip.GdipSetInterpolationMode(graphics, 7)
        if gdip.GdipLoadImageFromFile(str(resolved), ctypes.byref(image)) != 0 or not image.value:
            return False
        return gdip.GdipDrawImageRectI(graphics, image, int(x), int(y), int(w), int(h)) == 0
    finally:
        if image.value:
            gdip.GdipDisposeImage(image)
        if graphics.value:
            gdip.GdipDeleteGraphics(graphics)
        gdip.GdiplusShutdown(token)


def _compute_overlay_origin(
    work_left: int,
    work_top: int,
    work_right: int,
    work_bottom: int,
    width: int,
    height: int,
    position: str = "bottom-right",
    *,
    margin: int = 20,
) -> tuple[int, int]:
    """Compute top-left ``(x, y)`` for the desktop overlay inside the monitor work area."""
    pos = (position or "bottom-right").strip().lower()
    if pos in ("bottom-left", "top-left"):
        x = work_left + margin
    else:
        x = max(work_left + 12, work_right - width - margin)
    if pos in ("top-left", "top-right"):
        y = work_top + margin
    else:
        y = max(work_top + 12, work_bottom - height - margin)
    return int(x), int(y)


def _show_win32_overlay_popup(
    item: UnlockNotification,
    *,
    play_chime: bool = True,
    sound_pack: str = "classic",
    sound_volume: int = 75,
    data_dir: Path | None = None,
    hold_ms: int | None = None,
    position: str = "bottom-right",
) -> bool:
    """Render a borderless, always-on-top, non-focus-stealing Win32 achievement banner."""
    if sys.platform != "win32":
        return False

    grade = (item.grade or "").strip().lower()
    if grade not in _TIER_STYLE:
        grade = "standard"
    bg_col, accent_col, inner_col, glyph, header_text = _TIER_STYLE[grade]
    is_plat = grade == "platinum"
    width = 432 if is_plat else 392
    height = 108 if is_plat else 96
    display_hold_ms = hold_ms if hold_ms is not None else (5600 if is_plat else 4200)

    title_text = _clean_text(item.title, limit=80) or "Achievement Unlocked"
    game_text = _clean_text(item.game_name or "Global", limit=60)
    src_label = _SOURCE_LABELS.get(item.source, item.source or "Tracker")
    subtitle_text = f"{game_text} · {src_label}"
    desc_text = _clean_text(item.description, limit=90) if is_plat and item.description else ""

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HICON),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wintypes.HDC),
            ("fErase", wintypes.BOOL),
            ("rcPaint", wintypes.RECT),
            ("fRestore", wintypes.BOOL),
            ("fIncUpdate", wintypes.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
    user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
    user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    user32.SetWindowRgn.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.UpdateWindow.restype = wintypes.BOOL
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.EndPaint.restype = wintypes.BOOL
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.FillRect.restype = ctypes.c_int
    user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    user32.DrawTextW.restype = ctypes.c_int
    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, wintypes.LPVOID, wintypes.UINT]
    user32.SystemParametersInfoW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]

    gdi32.CreateSolidBrush.argtypes = [wintypes.DWORD]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    gdi32.CreatePen.restype = wintypes.HPEN
    gdi32.CreateRoundRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.CreateRoundRectRgn.restype = wintypes.HRGN
    gdi32.RoundRect.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    gdi32.RoundRect.restype = wintypes.BOOL
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.DWORD]
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

    # Place overlay in the user's chosen screen corner (respecting taskbar work area)
    work = wintypes.RECT()
    if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0):  # SPI_GETWORKAREA
        pos_x, pos_y = _compute_overlay_origin(
            work.left, work.top, work.right, work.bottom, width, height, position
        )
    else:
        pos_x, pos_y = 60, 60

    WM_PAINT = 0x000F
    WM_TIMER = 0x0113
    WM_LBUTTONUP = 0x0202
    WM_DESTROY = 0x0002
    WS_POPUP = 0x80000000
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_LAYERED = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000
    SW_SHOWNOACTIVATE = 4
    LWA_ALPHA = 0x02
    DT_LEFT = 0x0000
    DT_CENTER = 0x0001
    DT_VCENTER = 0x0004
    DT_SINGLELINE = 0x0020
    DT_NOPREFIX = 0x0800
    DT_END_ELLIPSIS = 0x8000

    fade_in_ms = 220
    fade_out_ms = 340
    tick_ms = 20
    elapsed = [0]

    hinst = kernel32.GetModuleHandleW(None)
    class_name = f"AchTrackerOverlay_{threading.get_ident()}_{os.getpid()}"

    font_eyebrow = gdi32.CreateFontW(-12, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
    font_title = gdi32.CreateFontW(-17, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
    font_sub = gdi32.CreateFontW(-13, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
    font_glyph = gdi32.CreateFontW(-26, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")

    brush_bg = gdi32.CreateSolidBrush(bg_col)
    brush_accent = gdi32.CreateSolidBrush(accent_col)
    brush_crest = gdi32.CreateSolidBrush(_rgb(24, 34, 58) if is_plat else _rgb(26, 33, 50))
    pen_border = gdi32.CreatePen(0, 2, accent_col)
    pen_inner = gdi32.CreatePen(0, 1, inner_col)

    def _wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_PAINT:
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            try:
                full_rc = wintypes.RECT(0, 0, width, height)
                user32.FillRect(hdc, ctypes.byref(full_rc), brush_bg)
                # Rounded card outline
                old_pen = gdi32.SelectObject(hdc, pen_border)
                old_br = gdi32.SelectObject(hdc, brush_bg)
                gdi32.RoundRect(hdc, 1, 1, width - 1, height - 1, 16, 16)
                if is_plat:
                    gdi32.SelectObject(hdc, pen_inner)
                    gdi32.RoundRect(hdc, 4, 4, width - 4, height - 4, 12, 12)
                # Left vertical tier stripe
                stripe_rc = wintypes.RECT(1, 10, 7, height - 10)
                user32.FillRect(hdc, ctypes.byref(stripe_rc), brush_accent)

                # Left trophy crest box (renders actual cached achievement icon via GDI+ if available)
                crest_size = 64 if is_plat else 56
                crest_x = 18
                crest_y = (height - crest_size) // 2
                gdi32.SelectObject(hdc, pen_border)
                gdi32.SelectObject(hdc, brush_crest)
                gdi32.RoundRect(hdc, crest_x, crest_y, crest_x + crest_size, crest_y + crest_size, 12, 12)

                gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
                old_font = gdi32.SelectObject(hdc, font_glyph)
                drew_icon = False
                if item.icon_file is not None:
                    drew_icon = _draw_gdiplus_image(
                        hdc,
                        item.icon_file,
                        crest_x + 3,
                        crest_y + 3,
                        crest_size - 6,
                        crest_size - 6,
                    )
                if not drew_icon:
                    gdi32.SetTextColor(hdc, accent_col)
                    rc_glyph = wintypes.RECT(crest_x, crest_y, crest_x + crest_size, crest_y + crest_size)
                    user32.DrawTextW(hdc, glyph, -1, ctypes.byref(rc_glyph), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)

                # Text column
                tx = crest_x + crest_size + 14
                tx_r = width - 16
                gdi32.SelectObject(hdc, font_eyebrow)
                gdi32.SetTextColor(hdc, accent_col)
                rc_eye = wintypes.RECT(tx, 14, tx_r, 32)
                user32.DrawTextW(hdc, header_text, -1, ctypes.byref(rc_eye), DT_LEFT | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS)

                gdi32.SelectObject(hdc, font_title)
                gdi32.SetTextColor(hdc, _rgb(248, 250, 252))
                rc_t = wintypes.RECT(tx, 34, tx_r, 58)
                user32.DrawTextW(hdc, title_text, -1, ctypes.byref(rc_t), DT_LEFT | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS)

                gdi32.SelectObject(hdc, font_sub)
                gdi32.SetTextColor(hdc, _rgb(148, 163, 184))
                rc_s = wintypes.RECT(tx, 60, tx_r, 79)
                user32.DrawTextW(hdc, subtitle_text, -1, ctypes.byref(rc_s), DT_LEFT | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS)

                if desc_text:
                    gdi32.SetTextColor(hdc, _rgb(186, 200, 222))
                    rc_d = wintypes.RECT(tx, 80, tx_r, height - 8)
                    user32.DrawTextW(hdc, desc_text, -1, ctypes.byref(rc_d), DT_LEFT | DT_SINGLELINE | DT_NOPREFIX | DT_END_ELLIPSIS)

                gdi32.SelectObject(hdc, old_font)
                gdi32.SelectObject(hdc, old_br)
                gdi32.SelectObject(hdc, old_pen)
            finally:
                user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == WM_TIMER:
            elapsed[0] += tick_ms
            t_ms = elapsed[0]
            total_ms = fade_in_ms + display_hold_ms + fade_out_ms
            if t_ms <= fade_in_ms:
                alpha = int(245 * (t_ms / max(1, fade_in_ms)))
                user32.SetLayeredWindowAttributes(hwnd, 0, max(10, min(245, alpha)), LWA_ALPHA)
            elif t_ms >= fade_in_ms + display_hold_ms:
                rem = max(0, total_ms - t_ms)
                alpha = int(245 * (rem / max(1, fade_out_ms)))
                user32.SetLayeredWindowAttributes(hwnd, 0, max(0, min(245, alpha)), LWA_ALPHA)
            if t_ms >= total_ms:
                user32.KillTimer(hwnd, 1)
                user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_LBUTTONUP:
            user32.KillTimer(hwnd, 1)
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wndproc_cb = WNDPROC(_wnd_proc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = wndproc_cb
    wc.hInstance = hinst
    wc.hbrBackground = brush_bg
    wc.lpszClassName = class_name

    atom = user32.RegisterClassExW(ctypes.byref(wc))
    hwnd = None
    try:
        if not atom:
            return False
        hwnd = user32.CreateWindowExW(
            WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_NOACTIVATE,
            class_name,
            "Achievement Unlocked",
            WS_POPUP,
            pos_x,
            pos_y,
            width,
            height,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            return False
        rgn = gdi32.CreateRoundRectRgn(0, 0, width + 1, height + 1, 18, 18)
        if rgn:
            user32.SetWindowRgn(hwnd, rgn, True)
        user32.SetLayeredWindowAttributes(hwnd, 0, 15, LWA_ALPHA)
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        user32.UpdateWindow(hwnd)
        if play_chime:
            play_trophy_chime(
                grade,
                sound_enabled=True,
                sound_pack=sound_pack,
                sound_volume=sound_volume,
                data_dir=data_dir,
            )
        user32.SetTimer(hwnd, 1, tick_ms, None)
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        return True
    finally:
        if atom:
            user32.UnregisterClassW(class_name, hinst)
        for obj in (font_eyebrow, font_title, font_sub, font_glyph, brush_bg, brush_accent, brush_crest, pen_border, pen_inner):
            if obj:
                gdi32.DeleteObject(obj)


class WindowsOverlayNotifier:
    """Show sleek, always-on-top, non-focus-stealing Win32 achievement popups + tiered chimes.

    Works reliably even when Windows Do Not Disturb / Focus Assist hides Action Center
    toasts, and works in both ``.venv`` and the standalone embeddable Python portable bundle.
    """

    def __init__(
        self,
        *,
        async_dispatch: bool = True,
        data_dir: Path | None = None,
        play_chime: bool = True,
    ) -> None:
        self._async = async_dispatch
        self._data_dir = data_dir
        self._play_chime = play_chime
        self._queue: queue.Queue[UnlockNotification] = queue.Queue()
        self._worker_lock = threading.Lock()
        self._worker_started = False

    def _read_prefs(self) -> tuple[str, bool, str, str, int]:
        if self._data_dir is None:
            return "desktop", self._play_chime, "bottom-right", "classic", 75
        try:
            s = load_user_settings(self._data_dir)
            return (
                s.notification_mode,
                bool(self._play_chime and s.sound_enabled),
                s.notification_position,
                s.sound_pack,
                s.sound_volume,
            )
        except OSError:
            return "desktop", self._play_chime, "bottom-right", "classic", 75

    def _sound_is_enabled(self) -> bool:
        return self._read_prefs()[1]

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                mode, sound_on, pos, spack, svol = self._read_prefs()
                if mode == "desktop":
                    _show_win32_overlay_popup(
                        item,
                        play_chime=sound_on,
                        sound_pack=spack,
                        sound_volume=svol,
                        data_dir=self._data_dir,
                        position=pos,
                    )
            except Exception:
                pass
            finally:
                self._queue.task_done()

    def _ensure_worker(self) -> None:
        with self._worker_lock:
            if not self._worker_started:
                t = threading.Thread(target=self._worker_loop, daemon=True)
                t.start()
                self._worker_started = True

    def notify(self, item: UnlockNotification) -> bool:
        if sys.platform != "win32":
            return False
        mode, sound_on, pos, spack, svol = self._read_prefs()
        if not self._async:
            return _show_win32_overlay_popup(
                item,
                play_chime=sound_on,
                sound_pack=spack,
                sound_volume=svol,
                data_dir=self._data_dir,
                position=pos,
            )
        if mode != "desktop":
            return False
        self._ensure_worker()
        self._queue.put(item)
        return True


def default_notifier(*, data_dir: Path | None = None) -> Notifier | None:
    if sys.platform == "win32" and "PYTEST_CURRENT_TEST" not in os.environ:
        return WindowsOverlayNotifier(async_dispatch=True, data_dir=data_dir)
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
