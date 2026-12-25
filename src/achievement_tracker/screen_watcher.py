"""Opt-in, 100% offline, anti-cheat-safe Windows Screen Watcher (OCR Popup & Milestone Detector).

Privacy & safety guarantees:
* **Off by default** — only runs when ``screen_watcher_enabled`` is explicitly turned on
  in Settings AND a tracked PC game is actively playing.
* **Zero game process handles** — captures only desktop display pixels via GDI
  ``CopyFromScreen`` (same mechanism as OBS/Discord screen share), 100% safe with
  Easy Anti-Cheat, Riot Vanguard, and BattlEye.
* **100% local & RAM-only** — uses Windows 10/11's built-in offline WinRT OCR
  (``Windows.Media.Ocr``); zero screenshots are ever written to disk and zero
  network calls are ever made.
* **Fast pixel-change gating** — computes an 8x8 luminance fingerprint per screen
  zone in RAM and skips OCR completely whenever the region hasn't changed.
* **Honest provenance** — records detected unlocks as ``source='game_connector'``,
  ``origin='connector'``, ``verification_level='connector_reported'``,
  ``adapter_id='screen_watcher'``.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Mapping, Sequence

from .dedup import normalize_achievement_title
from .plugins import ImportedAchievement
from .registry import canonical_title_key, find_game_loose
from .runs import record_active_run_unlocks_by_keys
from .timeutil import Clock, to_iso, utc_now
from .unlocks import record_imported_achievements, sync_derived_platinums

VISUAL_RULES_FILENAME = "visual_rules.json"
VALID_ZONES = frozenset({"bottom_right", "top_right", "top_center", "center", "any"})
CORNER_ZONES = ("bottom_right", "top_right", "top_center")
ALL_CAPTURE_ZONES = ("bottom_right", "top_right", "top_center", "center")

_NORM_WS_RE = re.compile(r"\s+")
_NORM_ALNUM_RE = re.compile(r"[^a-z0-9]+")

# Cue words that strongly indicate an on-screen achievement / trophy toast notification.
_POPUP_CUE_PHRASES: tuple[str, ...] = (
    "achievement unlocked",
    "achievement earned",
    "achievement completed",
    "trophy earned",
    "trophy unlocked",
    "new achievement",
    "you earned a trophy",
    "gamerscore",
    "platinum trophy",
    "gold trophy",
    "silver trophy",
    "bronze trophy",
    "achievement",
    "unlocked",
    "trophy",
)


class ScreenWatcherError(RuntimeError):
    """Error loading visual rules or running offline Windows OCR."""


@dataclass(frozen=True)
class VisualMilestoneRule:
    """Declarative, zero-eval screen-text trigger for one achievement."""

    id: str
    game: str
    achievement_key: str
    achievement_title: str
    zone: str = "center"  # "center" | "bottom_right" | "top_right" | "top_center" | "any"
    all_phrases: tuple[str, ...] = ()  # Every phrase must appear in the current frame
    context_phrases: tuple[str, ...] = ()  # At least one phrase must appear now or within recent_window_seconds
    recent_window_seconds: int = 90
    steam_appid: str | None = None
    builtin: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "game": self.game,
            "achievement_key": self.achievement_key,
            "achievement_title": self.achievement_title,
            "zone": self.zone,
            "all_phrases": list(self.all_phrases),
            "context_phrases": list(self.context_phrases),
            "recent_window_seconds": self.recent_window_seconds,
            "steam_appid": self.steam_appid,
            "builtin": self.builtin,
        }


@dataclass(frozen=True)
class ScreenWatchHit:
    game_id: int
    game_name: str
    newly_unlocked: int
    matched_titles: tuple[str, ...] = ()


# -- Built-in Visual Milestone Packs (Encrypted saves / silent achievements) --

BUILTIN_VISUAL_RULES: tuple[VisualMilestoneRule, ...] = (
    # ELDEN RING NIGHTREIGN (Steam 2622380) — Nightlord boss victory banners
    VisualMilestoneRule(
        id="builtin_nr_tricephalos",
        game="ELDEN RING NIGHTREIGN",
        steam_appid="2622380",
        achievement_key="ACH_TRICEPHALOS",
        achievement_title="Tricephalos",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("GLADIUS", "TRICEPHALOS", "BEAST OF NIGHT"),
        recent_window_seconds=120,
        builtin=True,
    ),
    VisualMilestoneRule(
        id="builtin_nr_gaping_jaw",
        game="ELDEN RING NIGHTREIGN",
        steam_appid="2622380",
        achievement_key="ACH_GAPING_JAW",
        achievement_title="Gaping Jaw",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("ADEL", "GAPING JAW", "BARON OF NIGHT"),
        recent_window_seconds=120,
        builtin=True,
    ),
    VisualMilestoneRule(
        id="builtin_nr_sentient_pest",
        game="ELDEN RING NIGHTREIGN",
        steam_appid="2622380",
        achievement_key="ACH_SENTIENT_PEST",
        achievement_title="Sentient Pest",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("GNOSTER", "SENTIENT PEST", "WISDOM OF NIGHT"),
        recent_window_seconds=120,
        builtin=True,
    ),
    VisualMilestoneRule(
        id="builtin_nr_augur",
        game="ELDEN RING NIGHTREIGN",
        steam_appid="2622380",
        achievement_key="ACH_AUGUR",
        achievement_title="Augur",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("MARIS", "AUGUR", "FATHOM OF NIGHT"),
        recent_window_seconds=120,
        builtin=True,
    ),
    VisualMilestoneRule(
        id="builtin_nr_equilibrious_beast",
        game="ELDEN RING NIGHTREIGN",
        steam_appid="2622380",
        achievement_key="ACH_EQUILIBRIOUS_BEAST",
        achievement_title="Equilibrious Beast",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("LIBRA", "EQUILIBRIOUS BEAST", "CREATURE OF NIGHT"),
        recent_window_seconds=120,
        builtin=True,
    ),
    VisualMilestoneRule(
        id="builtin_nr_darkdrift_knight",
        game="ELDEN RING NIGHTREIGN",
        steam_appid="2622380",
        achievement_key="ACH_DARKDRIFT_KNIGHT",
        achievement_title="Darkdrift Knight",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("FULGHOR", "DARKDRIFT KNIGHT", "CHAMPION OF NIGHTGLOW"),
        recent_window_seconds=120,
        builtin=True,
    ),
    VisualMilestoneRule(
        id="builtin_nr_fissure_in_the_fog",
        game="ELDEN RING NIGHTREIGN",
        steam_appid="2622380",
        achievement_key="ACH_FISSURE_IN_THE_FOG",
        achievement_title="Fissure in the Fog",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("CALIGO", "FISSURE IN THE FOG", "MIASMA OF NIGHT"),
        recent_window_seconds=120,
        builtin=True,
    ),
    VisualMilestoneRule(
        id="builtin_nr_night_aspect",
        game="ELDEN RING NIGHTREIGN",
        steam_appid="2622380",
        achievement_key="ACH_NIGHT_ASPECT",
        achievement_title="Night Aspect",
        zone="center",
        all_phrases=("NIGHTLORD FELLED",),
        context_phrases=("HEOLSTOR", "NIGHT ASPECT", "SHAPE OF NIGHT"),
        recent_window_seconds=120,
        builtin=True,
    ),
    # Print I Love U (Steam 4796160) — secret code screen cue
    VisualMilestoneRule(
        id="builtin_pilu_secret_code",
        game="Print I Love U",
        steam_appid="4796160",
        achievement_key="SECRET_CODE",
        achievement_title="Oxytocin",
        zone="any",
        all_phrases=("OXYTOCIN",),
        context_phrases=(),
        recent_window_seconds=30,
        builtin=True,
    ),
)


# -- Persistence for custom user visual rules (<data_dir>/visual_rules.json) --


def _rules_path(data_dir: Path) -> Path:
    return Path(data_dir) / VISUAL_RULES_FILENAME


def load_custom_visual_rules(data_dir: Path) -> list[VisualMilestoneRule]:
    path = _rules_path(data_dir)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = raw.get("rules") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if not isinstance(items, list):
        return []
    out: list[VisualMilestoneRule] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        rid = str(entry.get("id") or "").strip()
        game = str(entry.get("game") or "").strip()
        akey = str(entry.get("achievement_key") or "").strip()
        atitle = str(entry.get("achievement_title") or akey).strip()
        zone = str(entry.get("zone") or "any").strip().lower()
        if zone not in VALID_ZONES:
            zone = "any"
        all_p = tuple(
            str(p).strip()
            for p in (entry.get("all_phrases") or [])
            if isinstance(p, str) and p.strip()
        )
        ctx_p = tuple(
            str(p).strip()
            for p in (entry.get("context_phrases") or [])
            if isinstance(p, str) and p.strip()
        )
        if not (rid and game and (akey or atitle) and all_p):
            continue
        win = max(5, min(600, int(entry.get("recent_window_seconds") or 60)))
        out.append(
            VisualMilestoneRule(
                id=rid,
                game=game,
                achievement_key=akey or atitle,
                achievement_title=atitle or akey,
                zone=zone,
                all_phrases=all_p,
                context_phrases=ctx_p,
                recent_window_seconds=win,
                steam_appid=str(entry["steam_appid"]).strip() if entry.get("steam_appid") else None,
                builtin=False,
            )
        )
    return out


def save_custom_visual_rules(data_dir: Path, rules: Sequence[VisualMilestoneRule]) -> None:
    path = _rules_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "rules": [r.to_dict() for r in rules if not r.builtin],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def add_custom_visual_rule(
    data_dir: Path,
    *,
    game: str,
    achievement_key: str,
    achievement_title: str,
    phrases: Sequence[str],
    zone: str = "any",
    context_phrases: Sequence[str] = (),
    recent_window_seconds: int = 60,
) -> VisualMilestoneRule:
    clean_game = game.strip()
    clean_key = achievement_key.strip()
    clean_title = achievement_title.strip() or clean_key
    clean_phrases = tuple(p.strip() for p in phrases if p and p.strip())
    clean_ctx = tuple(p.strip() for p in context_phrases if p and p.strip())
    clean_zone = zone.strip().lower()
    if not clean_game:
        raise ValueError("game name must not be empty")
    if not clean_key and not clean_title:
        raise ValueError("achievement title or key must not be empty")
    if not clean_phrases:
        raise ValueError("at least one on-screen text phrase is required")
    if any(len(p) < 3 for p in clean_phrases):
        raise ValueError("each on-screen text phrase must be at least 3 characters")
    if clean_zone not in VALID_ZONES:
        raise ValueError(f"zone must be one of {sorted(VALID_ZONES)}")

    existing = load_custom_visual_rules(data_dir)
    slug = re.sub(r"[^a-z0-9]+", "_", f"{clean_game}_{clean_key or clean_title}".lower()).strip("_")[:48]
    rid = f"vr_{slug}_{int(time.time()) % 100000}"
    rule = VisualMilestoneRule(
        id=rid,
        game=clean_game,
        achievement_key=clean_key or clean_title,
        achievement_title=clean_title,
        zone=clean_zone,
        all_phrases=clean_phrases,
        context_phrases=clean_ctx,
        recent_window_seconds=max(5, min(600, int(recent_window_seconds))),
        builtin=False,
    )
    existing.append(rule)
    save_custom_visual_rules(data_dir, existing)
    return rule


def remove_custom_visual_rule(data_dir: Path, rule_id: str) -> bool:
    existing = load_custom_visual_rules(data_dir)
    kept = [r for r in existing if r.id != rule_id]
    if len(kept) == len(existing):
        return False
    save_custom_visual_rules(data_dir, kept)
    return True


def list_all_visual_rules(data_dir: Path) -> list[VisualMilestoneRule]:
    return [*BUILTIN_VISUAL_RULES, *load_custom_visual_rules(data_dir)]


# -- Pure Text Normalization & Anti-False-Positive Matching -------------------


def _norm_ocr_text(raw: str) -> str:
    return _NORM_WS_RE.sub(" ", _NORM_ALNUM_RE.sub(" ", raw.casefold())).strip()


def _has_popup_cue(norm_text: str) -> bool:
    if not norm_text:
        return False
    return any(cue in norm_text for cue in _POPUP_CUE_PHRASES)


def _phrase_in_ocr(phrase: str, norm_ocr: str) -> bool:
    """Check if a target phrase appears in OCR output (exact substring or tolerant OCR fuzzy window)."""
    target = _norm_ocr_text(phrase)
    if not target or not norm_ocr:
        return False
    if target in norm_ocr:
        return True
    # Only allow slight OCR typos (e.g. I/l/1, O/0) for phrases >= 7 chars
    if len(target) < 7:
        return False
    t_words = target.split()
    o_words = norm_ocr.split()
    n = len(t_words)
    if len(o_words) < n:
        return False
    for i in range(len(o_words) - n + 1):
        cand = " ".join(o_words[i : i + n])
        if SequenceMatcher(None, target, cand).ratio() >= 0.88:
            return True
    return False


def match_popup_ocr_to_achievements(
    ocr_by_zone: Mapping[str, str],
    locked_achievements: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Match corner-zone achievement popup OCR text against a game's locked achievements.

    Anti-false-positive rules:
    * Requires an achievement/trophy popup cue word in the same corner for any title
      shorter than 12 chars or fewer than 3 words.
    * Without a cue word, only matches distinctive multi-word titles (>= 12 chars AND
      >= 3 words) that appear verbatim in the corner OCR text.
    """
    matched: dict[str, dict[str, Any]] = {}
    for zone in CORNER_ZONES:
        raw = ocr_by_zone.get(zone) or ""
        norm = _norm_ocr_text(raw)
        if len(norm) < 5:
            continue
        has_cue = _has_popup_cue(norm)
        for ach in locked_achievements:
            title = str(ach.get("title") or "").strip()
            key = str(ach.get("key") or "").strip()
            if not title or not key:
                continue
            norm_title = _norm_ocr_text(title)
            if len(norm_title) < 4:
                continue
            words = norm_title.split()
            if has_cue:
                # With an explicit popup cue ("Achievement Unlocked", "Trophy Earned", etc.),
                # allow exact or high-similarity OCR match (min 5 chars or exact token).
                if len(norm_title) < 5:
                    if f" {norm_title} " in f" {norm} ":
                        matched[key] = dict(ach)
                elif _phrase_in_ocr(title, norm):
                    matched[key] = dict(ach)
            else:
                # Without a popup cue, be very strict to prevent HUD/dialogue false positives!
                if len(norm_title) >= 12 and len(words) >= 3 and norm_title in norm:
                    matched[key] = dict(ach)
    return list(matched.values())


def match_milestone_rules(
    *,
    ocr_by_zone: Mapping[str, str],
    recent_history: Sequence[tuple[float, str]],
    now_mono: float,
    rules: Sequence[VisualMilestoneRule],
) -> list[VisualMilestoneRule]:
    """Evaluate declarative visual milestone rules against current frame + recent OCR history."""
    norm_by_zone = {z: _norm_ocr_text(t) for z, t in ocr_by_zone.items() if t}
    combined_now = " ".join(norm_by_zone.values()).strip()
    if not combined_now:
        return []

    hits: list[VisualMilestoneRule] = []
    for rule in rules:
        if not rule.all_phrases:
            continue
        zone_text = combined_now if rule.zone == "any" else norm_by_zone.get(rule.zone, "")
        if not zone_text:
            continue
        if not all(_phrase_in_ocr(p, zone_text) for p in rule.all_phrases):
            continue
        if rule.context_phrases:
            cutoff = now_mono - float(rule.recent_window_seconds)
            recent_blob = combined_now + " " + " ".join(
                txt for ts, txt in recent_history if ts >= cutoff
            )
            if not any(_phrase_in_ocr(cp, recent_blob) for cp in rule.context_phrases):
                continue
        hits.append(rule)
    return hits


# -- Persistent Offline Windows WinRT OCR Worker (100% RAM-only) --------------

_PS_OCR_WORKER_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}
Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function AwaitOp($WinRtTask, $ResultType) {
    $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

$eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $eng) {
    [Console]::Out.WriteLine('{"ready":false,"error":"Windows OCR language pack unavailable"}')
    [Console]::Out.Flush()
    exit 1
}
$langTag = $eng.RecognizerLanguage.LanguageTag
[Console]::Out.WriteLine(('{"ready":true,"lang":"' + $langTag + '"}'))
[Console]::Out.Flush()

$lastHashes = @{}

function Get-ZoneHash($bmp) {
    $small = New-Object System.Drawing.Bitmap(8, 8)
    $gs = [System.Drawing.Graphics]::FromImage($small)
    $gs.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::Low
    $gs.DrawImage($bmp, 0, 0, 8, 8)
    $gs.Dispose()
    $sb = New-Object System.Text.StringBuilder(64)
    for ($y = 0; $y -lt 8; $y++) {
        for ($x = 0; $x -lt 8; $x++) {
            $c = $small.GetPixel($x, $y)
            $lum = [int](($c.R * 3 + $c.G * 6 + $c.B) / 160)
            [void]$sb.Append([char](48 + [Math]::Min(15, $lum)))
        }
    }
    $small.Dispose()
    return $sb.ToString()
}

function Run-OcrOnBitmap($bmp) {
    $ms = New-Object System.IO.MemoryStream
    $bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
    $ms.Position = 0
    $ras = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($ms)
    $dec = AwaitOp ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $sbmp = AwaitOp ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = AwaitOp ($eng.RecognizeAsync($sbmp)) ([Windows.Media.Ocr.OcrResult])
    $sbmp.Dispose()
    $ras.Dispose()
    $ms.Dispose()
    if ($null -eq $res) { return "" }
    return [string]$res.Text
}

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $line = $line.Trim()
    if ($line -eq 'QUIT') { break }
    $req = $null
    try { $req = $line | ConvertFrom-Json } catch { continue }
    $force = [bool]$req.force
    $zonesReq = @($req.zones)
    if ($zonesReq.Count -eq 0) { $zonesReq = @('bottom_right', 'top_right', 'top_center') }

    $bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
    $sw = $bounds.Width
    $sh = $bounds.Height
    $outZones = @{}
    $ocrRan = 0

    foreach ($z in $zonesReq) {
        $rx = 0; $ry = 0; $rw = 320; $rh = 180
        if ($z -eq 'bottom_right') {
            $rw = [int]($sw * 0.36); $rh = [int]($sh * 0.22); $rx = $sw - $rw; $ry = $sh - $rh
        } elseif ($z -eq 'top_right') {
            $rw = [int]($sw * 0.36); $rh = [int]($sh * 0.22); $rx = $sw - $rw; $ry = 0
        } elseif ($z -eq 'top_center') {
            $rw = [int]($sw * 0.44); $rh = [int]($sh * 0.16); $rx = [int](($sw - $rw) / 2); $ry = 0
        } elseif ($z -eq 'center') {
            $rw = [int]($sw * 0.62); $rh = [int]($sh * 0.42); $rx = [int](($sw - $rw) / 2); $ry = [int](($sh - $rh) / 2)
        } else {
            continue
        }
        if ($rw -lt 32 -or $rh -lt 32) { continue }
        try {
            $bmp = New-Object System.Drawing.Bitmap($rw, $rh)
            $g = [System.Drawing.Graphics]::FromImage($bmp)
            $g.CopyFromScreen($bounds.X + $rx, $bounds.Y + $ry, 0, 0, $bmp.Size)
            $g.Dispose()
            $h = Get-ZoneHash $bmp
            if ($force -or ($lastHashes[$z] -ne $h)) {
                $lastHashes[$z] = $h
                $txt = Run-OcrOnBitmap $bmp
                $outZones[$z] = $txt
                $ocrRan++
            }
            $bmp.Dispose()
        } catch {
            # Ignore locked desktop / UAC secure desktop frames cleanly
        }
    }
    $payload = @{ ok = $true; lang = $langTag; ocr_ran = $ocrRan; zones = $outZones } | ConvertTo-Json -Compress
    [Console]::Out.WriteLine($payload)
    [Console]::Out.Flush()
}
"""


class WindowsOcrWorker:
    """Persistent hidden PowerShell WinRT OCR helper (zero disk writes, zero third-party deps)."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[str] | None = None
        self.language: str | None = None
        self.last_error: str | None = None

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> bool:
        if sys.platform != "win32":
            self.last_error = "Offline Windows OCR is only supported on Windows 10/11."
            return False
        if self.is_running():
            return True
        enc = base64.b64encode(_PS_OCR_WORKER_SCRIPT.encode("utf-16-le")).decode("ascii")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            self._proc = subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-EncodedCommand",
                    enc,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
            )
            assert self._proc.stdout is not None
            ready_line = self._proc.stdout.readline()
            if not ready_line:
                self.stop()
                self.last_error = "Windows OCR worker failed to initialize."
                return False
            doc = json.loads(ready_line)
            if not doc.get("ready"):
                self.last_error = str(doc.get("error") or "Windows OCR unavailable")
                self.stop()
                return False
            self.language = str(doc.get("lang") or "en-US")
            self.last_error = None
            return True
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            self.last_error = str(exc)
            self.stop()
            return False

    def scan_zones(self, zones: Sequence[str], *, force: bool = False) -> dict[str, str]:
        if not self.is_running():
            if not self.start():
                return {}
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        try:
            req = json.dumps({"zones": list(zones), "force": bool(force)})
            self._proc.stdin.write(req + "\n")
            self._proc.stdin.flush()
            resp_line = self._proc.stdout.readline()
            if not resp_line:
                self.stop()
                return {}
            doc = json.loads(resp_line, strict=False)
            raw_zones = doc.get("zones")
            if not isinstance(raw_zones, dict):
                return {}
            return {
                str(k): str(v)
                for k, v in raw_zones.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
        except (OSError, json.JSONDecodeError, ValueError):
            self.stop()
            return {}

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass


def test_windows_ocr_now() -> dict[str, Any]:
    """One-shot self-test verifying Windows built-in offline OCR works in RAM."""
    if sys.platform != "win32":
        return {"ok": False, "supported": False, "error": "Offline Windows OCR requires Windows 10/11."}
    t0 = time.monotonic()
    worker = WindowsOcrWorker()
    try:
        if not worker.start():
            return {
                "ok": False,
                "supported": False,
                "error": worker.last_error or "Windows OCR could not start.",
            }
        zones = worker.scan_zones(["bottom_right", "top_right", "center"], force=True)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        total_chars = sum(len(v) for v in zones.values())
        return {
            "ok": True,
            "supported": True,
            "language": worker.language or "en-US",
            "elapsed_ms": elapsed_ms,
            "chars_detected": total_chars,
        }
    finally:
        worker.stop()


# -- Live Screen Watcher Manager (wired into monitor loop) --------------------


class LiveScreenWatcher:
    """Opt-in live gameplay screen watcher managed by ``run_monitor``."""

    def __init__(
        self,
        *,
        data_dir: Path,
        worker: WindowsOcrWorker | None = None,
        poll_interval_seconds: float = 2.0,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._worker = worker or WindowsOcrWorker()
        self._poll_interval = max(1.0, float(poll_interval_seconds))
        self._last_scan_mono = 0.0
        self._recent_history: dict[int, list[tuple[float, str]]] = {}
        self._suppress_until_mono = 0.0

    def suppress_briefly(self, seconds: float = 6.0) -> None:
        """Pause corner OCR briefly right after our own overlay pops so we never scan our own toast."""
        self._suppress_until_mono = max(self._suppress_until_mono, time.monotonic() + seconds)

    def stop(self) -> None:
        self._worker.stop()
        self._recent_history.clear()

    def _rules_for_game(
        self, conn: sqlite3.Connection, game_id: int, game_name: str
    ) -> list[VisualMilestoneRule]:
        all_rules = list_all_visual_rules(self._data_dir)
        game_ck = canonical_title_key(game_name)
        steam_ids = {
            str(r[0]).strip()
            for r in conn.execute(
                "SELECT external_id FROM game_external_ids WHERE game_id = ? AND lower(platform) = 'steam'",
                (game_id,),
            ).fetchall()
        }
        matched: list[VisualMilestoneRule] = []
        for r in all_rules:
            if r.steam_appid and r.steam_appid in steam_ids:
                matched.append(r)
            elif canonical_title_key(r.game) == game_ck:
                matched.append(r)
        return matched

    def poll(
        self,
        conn: sqlite3.Connection,
        *,
        active_game_ids: Sequence[int],
        enabled: bool,
        clock: Clock = utc_now,
    ) -> list[ScreenWatchHit]:
        if not enabled or not active_game_ids:
            if self._worker.is_running():
                self._worker.stop()
            if not active_game_ids:
                self._recent_history.clear()
            return []

        now_mono = time.monotonic()
        if now_mono - self._last_scan_mono < self._poll_interval:
            return []
        self._last_scan_mono = now_mono

        # Resolve active games + their milestone rules + locked achievements
        active_info: list[tuple[int, str, list[VisualMilestoneRule], list[dict[str, Any]]]] = []
        need_center = False
        for gid in dict.fromkeys(int(x) for x in active_game_ids):
            grow = conn.execute(
                "SELECT name FROM games WHERE id = ? AND coalesce(category, 'game') = 'game' AND coalesce(hidden, 0) = 0",
                (gid,),
            ).fetchone()
            if grow is None:
                continue
            gname = str(grow["name"])
            rules = self._rules_for_game(conn, gid, gname)
            if any(r.zone in ("center", "any") for r in rules):
                need_center = True

            # Check if this game has an active Replay Run — if so, also watch achievements
            # not yet re-earned in that Replay Run (even if permanently unlocked!)
            active_run_row = conn.execute(
                "SELECT id FROM game_runs WHERE game_id = ? AND active = 1 ORDER BY id DESC LIMIT 1",
                (gid,),
            ).fetchone()
            active_run_id = int(active_run_row["id"]) if active_run_row is not None else None
            run_unlocked_keys: set[str] = set()
            run_unlocked_titles: set[str] = set()
            if active_run_id is not None:
                for rr in conn.execute(
                    """
                    SELECT a.key, a.title
                    FROM achievements a
                    JOIN game_run_unlocks ru ON ru.achievement_id = a.id
                    WHERE ru.run_id = ?
                    """,
                    (active_run_id,),
                ):
                    run_unlocked_keys.add(str(rr["key"]).casefold())
                    if rr["title"]:
                        run_unlocked_titles.add(normalize_achievement_title(str(rr["title"])))

            # Locked achievements for this game (permanently locked, OR locked in the active Replay Run)
            unlocked_keys: set[str] = set()
            unlocked_titles: set[str] = set()
            for ur in conn.execute(
                """
                SELECT a.key, a.title
                FROM achievements a
                JOIN achievement_unlocks u ON u.achievement_id = a.id
                WHERE a.game_id = ?
                """,
                (gid,),
            ):
                unlocked_keys.add(str(ur["key"]).casefold())
                if ur["title"]:
                    unlocked_titles.add(normalize_achievement_title(str(ur["title"])))

            locked: list[dict[str, Any]] = []
            seen_lk: set[str] = set()
            for ar in conn.execute(
                """
                SELECT key, title, description, grade, icon_url, icon_locked_url,
                       is_hidden, rarity_percent, group_id, group_name, is_dlc
                FROM achievements
                WHERE game_id = ?
                ORDER BY CASE source WHEN 'platform_import' THEN 0 WHEN 'emulator' THEN 1 ELSE 2 END, id
                """,
                (gid,),
            ):
                k_low = str(ar["key"]).casefold()
                nt = normalize_achievement_title(str(ar["title"] or ""))
                if k_low in seen_lk:
                    continue
                perm_done = k_low in unlocked_keys or (bool(nt) and nt in unlocked_titles)
                run_done = (
                    active_run_id is None
                    or k_low in run_unlocked_keys
                    or (bool(nt) and nt in run_unlocked_titles)
                )
                if perm_done and run_done:
                    continue
                seen_lk.add(k_low)
                locked.append(dict(ar))

            if locked or rules:
                active_info.append((gid, gname, rules, locked))

        if not active_info:
            return []

        zones = list(ALL_CAPTURE_ZONES if need_center else CORNER_ZONES)
        ocr_by_zone = self._worker.scan_zones(zones)
        if not ocr_by_zone:
            return []

        suppress_corners = now_mono < self._suppress_until_mono
        corner_filtered = (
            {k: v for k, v in ocr_by_zone.items() if k not in CORNER_ZONES}
            if suppress_corners
            else ocr_by_zone
        )

        hits: list[ScreenWatchHit] = []
        now_dt = clock()
        for gid, gname, rules, locked in active_info:
            # Maintain a bounded 3-minute rolling OCR history per active game (in RAM only)
            hist = self._recent_history.setdefault(gid, [])
            combined_norm = _norm_ocr_text(" ".join(ocr_by_zone.values()))
            if combined_norm:
                hist.append((now_mono, combined_norm))
                cutoff = now_mono - 180.0
                if len(hist) > 120:
                    hist[:] = [(ts, t) for ts, t in hist if ts >= cutoff][-90:]

            to_unlock: dict[str, ImportedAchievement] = {}
            by_key = {str(a["key"]).casefold(): a for a in locked}
            by_norm_title = {
                normalize_achievement_title(str(a["title"] or "")): a
                for a in locked
                if a.get("title")
            }

            # 1. Corner Achievement Popup OCR matches
            for m in match_popup_ocr_to_achievements(corner_filtered, locked):
                k = str(m["key"])
                to_unlock[k.casefold()] = ImportedAchievement(
                    key=k,
                    title=str(m["title"] or k),
                    description=m.get("description"),
                    achieved=True,
                    unlocked_at=now_dt,
                    platform="local",
                    grade=m.get("grade"),
                    icon_url=m.get("icon_url"),
                    icon_locked_url=m.get("icon_locked_url"),
                    is_hidden=bool(m.get("is_hidden")),
                    rarity_percent=m.get("rarity_percent"),
                    group_id=m.get("group_id"),
                    group_name=m.get("group_name"),
                    is_dlc=bool(m.get("is_dlc")),
                    payload={"detected_by": "screen_watcher_popup"},
                )

            # 2. Declarative Visual Milestone Rule matches
            if rules:
                for mr in match_milestone_rules(
                    ocr_by_zone=ocr_by_zone,
                    recent_history=hist,
                    now_mono=now_mono,
                    rules=rules,
                ):
                    ref = by_key.get(mr.achievement_key.casefold()) or by_norm_title.get(
                        normalize_achievement_title(mr.achievement_title)
                    )
                    if ref is None:
                        # Skip if already unlocked
                        already_done = conn.execute(
                            """
                            SELECT 1 FROM achievements a
                            JOIN achievement_unlocks u ON u.achievement_id = a.id
                            WHERE a.game_id = ? AND (lower(a.key) = ? OR lower(a.title) = ?)
                            LIMIT 1
                            """,
                            (gid, mr.achievement_key.casefold(), mr.achievement_title.casefold()),
                        ).fetchone()
                        if already_done is not None:
                            continue
                        k = mr.achievement_key
                        to_unlock[k.casefold()] = ImportedAchievement(
                            key=k,
                            title=mr.achievement_title,
                            description=None,
                            achieved=True,
                            unlocked_at=now_dt,
                            platform="local",
                            payload={"detected_by": "screen_watcher_rule", "rule_id": mr.id},
                        )
                    else:
                        k = str(ref["key"])
                        to_unlock[k.casefold()] = ImportedAchievement(
                            key=k,
                            title=str(ref["title"] or mr.achievement_title),
                            description=ref.get("description"),
                            achieved=True,
                            unlocked_at=now_dt,
                            platform="local",
                            grade=ref.get("grade"),
                            icon_url=ref.get("icon_url"),
                            icon_locked_url=ref.get("icon_locked_url"),
                            is_hidden=bool(ref.get("is_hidden")),
                            rarity_percent=ref.get("rarity_percent"),
                            group_id=ref.get("group_id"),
                            group_name=ref.get("group_name"),
                            is_dlc=bool(ref.get("is_dlc")),
                            payload={"detected_by": "screen_watcher_rule", "rule_id": mr.id},
                        )

            if not to_unlock:
                continue

            items = list(to_unlock.values())
            summary = record_imported_achievements(
                conn,
                game_id=gid,
                items=items,
                source="game_connector",
                origin="connector",
                verification_level="connector_reported",
                adapter_id="screen_watcher",
                clock=clock,
            )
            run_added = record_active_run_unlocks_by_keys(
                conn,
                gid,
                [(it.key, to_iso(now_dt)) for it in items],
                has_per_item_timestamps=True,
                allow_preexisting=True,
                clock=clock,
            )
            total_new = summary.newly_unlocked + (run_added if summary.newly_unlocked == 0 else 0)
            if summary.newly_unlocked > 0:
                sync_derived_platinums(conn, game_id=gid, clock=clock)
            if total_new > 0:
                self.suppress_briefly(6.0)
                hits.append(
                    ScreenWatchHit(
                        game_id=gid,
                        game_name=gname,
                        newly_unlocked=total_new,
                        matched_titles=tuple(it.title for it in items),
                    )
                )
        return hits
