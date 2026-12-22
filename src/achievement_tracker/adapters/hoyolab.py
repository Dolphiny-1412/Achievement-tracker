"""Optional read-only HoYoLAB Battle Chronicle summary adapter for Zenless Zone Zero.

Security & anti-cheat safety:
* **Disabled by default** behind ``BUILTIN_MANIFESTS["hoyolab"]`` (``network:hoyolab``).
* **Zero contact with ``ZenlessZoneZero.exe`` or ``HoYoKProtect``** — strictly HTTPS
  GET calls against HoYoLAB's public Battle Chronicle web endpoints.
* Session cookies (``hoyolab_ltuid``, ``hoyolab_ltoken``) live only in Windows
  Credential Manager or environment variables (never saved to SQLite or JSON).
* Honest scope: HoYoLAB exposes account summary stats (Inter-Knot level, total
  in-game achievement count, Agents, Bangboos, active days) — not individual
  achievement IDs.
"""

from __future__ import annotations

import hashlib
import json
import random
import string
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from ..plugins import BUILTIN_MANIFESTS, require_plugin_enabled
from ..timeutil import Clock, to_iso, utc_now
from . import AdapterError, HttpFetcher, UrllibFetcher, parse_json_body

HOYOLAB_ALLOWED_HOSTS = frozenset(
    {
        "bbs-api-os.hoyolab.com",
        "sg-public-api.hoyolab.com",
    }
)
_CARD_URL = "https://bbs-api-os.hoyolab.com/game_record/card/wapi/getGameRecordCard"
_ZZZ_INDEX_URL = "https://sg-public-api.hoyolab.com/event/game_record_zzz/api/zzz/index"
_HOYOLAB_OS_SALT = "6s25k4kxs0p5owphg5vr512fdabbux4v"
STATE_FILENAME = "hoyolab_zzz.json"


def _generate_os_ds() -> str:
    """Generate the standard HoYoLAB OS web Dynamic Secret (DS) request header."""
    t = int(time.time())
    r = "".join(random.choices(string.ascii_letters + string.digits, k=6))
    digest = hashlib.md5(f"salt={_HOYOLAB_OS_SALT}&t={t}&r={r}".encode("utf-8")).hexdigest()
    return f"{t},{r},{digest}"


@dataclass(frozen=True)
class HoyoLabZzzSummary:
    uid: str
    server: str
    nickname: str
    inter_knot_level: int
    achievement_count: int
    active_days: int
    agents_count: int
    bangboos_count: int
    world_level_name: str
    synced_at: str


def hoyolab_state_path(data_dir: Path) -> Path:
    return data_dir / STATE_FILENAME


def load_hoyolab_zzz_state(data_dir: Path) -> dict[str, Any]:
    path = hoyolab_state_path(data_dir)
    empty: dict[str, Any] = {
        "uid": "",
        "server": "",
        "nickname": "",
        "inter_knot_level": 0,
        "achievement_count": 0,
        "active_days": 0,
        "agents_count": 0,
        "bangboos_count": 0,
        "world_level_name": "",
        "synced_at": None,
    }
    if not path.is_file():
        return empty
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(raw, dict):
        return empty
    for k in empty:
        if k in raw:
            empty[k] = raw[k]
    return empty


def _save_hoyolab_zzz_state(data_dir: Path, summary: HoyoLabZzzSummary) -> None:
    path = hoyolab_state_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "uid": summary.uid,
        "server": summary.server,
        "nickname": summary.nickname,
        "inter_knot_level": summary.inter_knot_level,
        "achievement_count": summary.achievement_count,
        "active_days": summary.active_days,
        "agents_count": summary.agents_count,
        "bangboos_count": summary.bangboos_count,
        "world_level_name": summary.world_level_name,
        "synced_at": summary.synced_at,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _hoyo_get(url: str, fetcher: HttpFetcher) -> dict[str, Any]:
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in HOYOLAB_ALLOWED_HOSTS:
        raise AdapterError(f"refusing request to disallowed HoYoLAB host: {parts.hostname!r}")
    resp = fetcher.get(url, timeout=15.0)
    if resp.status != 200:
        raise AdapterError(f"HoYoLAB returned HTTP {resp.status}")
    doc = parse_json_body(resp)
    retcode = doc.get("retcode")
    if retcode not in (0, None):
        msg = str(doc.get("message") or f"retcode {retcode}")
        raise AdapterError(f"HoYoLAB API error ({retcode}): {msg}")
    data = doc.get("data")
    return data if isinstance(data, dict) else {}


def sync_hoyolab_zzz_summary(
    *,
    data_dir: Path,
    ltuid: str,
    ltoken: str,
    uid: str | None = None,
    server: str | None = None,
    fetcher: HttpFetcher | None = None,
    clock: Clock = utc_now,
) -> HoyoLabZzzSummary:
    """Fetch read-only Zenless Zone Zero Battle Chronicle summary stats from HoYoLAB."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["hoyolab"],
        data_dir=data_dir,
        required_permission="network:hoyolab",
    )
    clean_uid_cookie = (ltuid or "").strip()
    clean_tok_cookie = (ltoken or "").strip()
    if not clean_uid_cookie or not clean_tok_cookie:
        raise AdapterError(
            "HoYoLAB cookies not configured — run 'achievement-tracker secret set hoyolab_ltuid' "
            "and 'achievement-tracker secret set hoyolab_ltoken'"
        )

    if clean_tok_cookie.startswith("v2_"):
        cookie_hdr = f"ltuid_v2={clean_uid_cookie}; ltoken_v2={clean_tok_cookie}"
    else:
        cookie_hdr = f"ltuid={clean_uid_cookie}; ltoken={clean_tok_cookie}"
    http = fetcher or UrllibFetcher(
        allowed_hosts=HOYOLAB_ALLOWED_HOSTS,
        extra_headers={
            "Cookie": cookie_hdr,
            "DS": _generate_os_ds(),
            "x-rpc-language": "en-us",
            "x-rpc-app_version": "1.5.0",
            "x-rpc-client_type": "5",
            "Origin": "https://act.hoyolab.com",
            "Referer": "https://act.hoyolab.com/",
        },
    )

    resolved_uid = (uid or "").strip()
    resolved_server = (server or "").strip()
    nickname = ""
    ik_level = 0

    if not resolved_uid or not resolved_server:
        card_url = f"{_CARD_URL}?{urlencode({'uid': clean_uid_cookie})}"
        card_data = _hoyo_get(card_url, http)
        card_list = card_data.get("list")
        if not isinstance(card_list, list) or not card_list:
            raise AdapterError("No games found on this HoYoLAB Battle Chronicle account.")
        zzz_cards = [
            c
            for c in card_list
            if isinstance(c, dict)
            and (
                int(c.get("game_id") or 0) == 8
                or "zenless" in str(c.get("game_name") or "").lower()
                or "nap" in str(c.get("region") or "").lower()
            )
        ]
        if not zzz_cards:
            raise AdapterError(
                "No Zenless Zone Zero Battle Chronicle found on this HoYoLAB account "
                "(open ZZZ Battle Chronicle once on hoyolab.com to initialize it)."
            )
        best = max(zzz_cards, key=lambda r: int(r.get("level") or 0))
        resolved_uid = resolved_uid or str(best.get("game_role_id") or best.get("game_uid") or "").strip()
        resolved_server = resolved_server or str(best.get("region") or "").strip()
        nickname = str(best.get("nickname") or "").strip()
        ik_level = int(best.get("level") or 0)

    idx_url = f"{_ZZZ_INDEX_URL}?{urlencode({'role_id': resolved_uid, 'server': resolved_server, 'lang': 'en-us'})}"
    idx_data = _hoyo_get(idx_url, http)
    stats = idx_data.get("stats") if isinstance(idx_data.get("stats"), dict) else {}
    cur_role = idx_data.get("cur_head_icon_url")
    _ = cur_role

    ach_count = int(stats.get("achievement_count") or stats.get("achievements") or 0)
    active_days = int(stats.get("active_days") or 0)
    agents_count = int(stats.get("avatar_num") or len(idx_data.get("avatar_list") or []))
    bangboos_count = int(stats.get("buddy_num") or len(idx_data.get("buddy_list") or []))
    world_level = str(stats.get("world_level_name") or "").strip()
    if not nickname:
        nickname = str(idx_data.get("nickname") or resolved_uid)

    summary = HoyoLabZzzSummary(
        uid=resolved_uid,
        server=resolved_server,
        nickname=nickname,
        inter_knot_level=ik_level,
        achievement_count=ach_count,
        active_days=active_days,
        agents_count=agents_count,
        bangboos_count=bangboos_count,
        world_level_name=world_level,
        synced_at=to_iso(clock()),
    )
    _save_hoyolab_zzz_state(data_dir, summary)
    return summary
