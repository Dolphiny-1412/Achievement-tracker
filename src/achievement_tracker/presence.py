"""Lightweight local cache for live remote/console playing presence (PS5, PS4, Steam).

The background monitor polls connected console/cloud APIs (e.g. PlayStation
Network ``basicPresences``, Steam ``GetPlayerSummaries``) every ~30 seconds and
atomically writes the active playing status into ``<data_dir>/live_presence.json``.
``GET /api/summary`` reads only this local file (zero network latency) and
ignores entries older than :data:`MAX_PRESENCE_AGE_SECONDS`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

from .timeutil import Clock, from_iso, to_iso, utc_now

LIVE_PRESENCE_FILENAME = "live_presence.json"
MAX_PRESENCE_AGE_SECONDS = 120.0


@dataclass(frozen=True)
class RemotePlayingEntry:
    source: str          # "psn" | "steam"
    title: str           # e.g. "Grand Theft Auto VI"
    device: str          # e.g. "PS5", "PS4", "PS3", "PS Vita", "Steam"
    started_at: str      # UTC ISO when first observed playing this title
    external_id: str | None = None   # npTitleId or steam AppID
    details: str | None = None       # optional in-game rich status text

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "title": self.title,
            "device": self.device,
            "started_at": self.started_at,
            "external_id": self.external_id,
            "details": self.details,
        }


def save_live_presence(
    data_dir: Path,
    entries: Sequence[RemotePlayingEntry],
    *,
    clock: Clock = utc_now,
) -> None:
    """Atomically write current remote playing entries to ``live_presence.json``."""
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / LIVE_PRESENCE_FILENAME
    tmp = data_dir / f"{LIVE_PRESENCE_FILENAME}.tmp"
    payload = {
        "checked_at": to_iso(clock()),
        "entries": [e.to_dict() for e in entries],
    }
    try:
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def load_live_presence(
    data_dir: Path | None,
    *,
    now: datetime | None = None,
    max_age_seconds: float = MAX_PRESENCE_AGE_SECONDS,
) -> list[RemotePlayingEntry]:
    """Return non-stale remote playing entries from ``live_presence.json``."""
    if data_dir is None:
        return []
    path = data_dir / LIVE_PRESENCE_FILENAME
    if not path.is_file():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(doc, dict):
        return []
    checked_raw = doc.get("checked_at")
    if not isinstance(checked_raw, str):
        return []
    try:
        checked_dt = from_iso(checked_raw)
    except ValueError:
        return []
    ref_now = now if now is not None else utc_now()
    if (ref_now - checked_dt) > timedelta(seconds=max_age_seconds):
        return []
    raw_entries = doc.get("entries")
    if not isinstance(raw_entries, list):
        return []
    out: list[RemotePlayingEntry] = []
    for item in raw_entries[:10]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        device = str(item.get("device") or "").strip()
        source = str(item.get("source") or "").strip().lower()
        started_at = str(item.get("started_at") or checked_raw).strip()
        if not title or not device or source not in {"psn", "steam"}:
            continue
        out.append(
            RemotePlayingEntry(
                source=source,
                title=title,
                device=device,
                started_at=started_at,
                external_id=str(item["external_id"]).strip() if item.get("external_id") else None,
                details=str(item["details"]).strip() if item.get("details") else None,
            )
        )
    return out
