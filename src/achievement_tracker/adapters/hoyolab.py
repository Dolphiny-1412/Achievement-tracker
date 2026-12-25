"""Optional read-only HoYoLAB Battle Chronicle summary adapter (ZZZ, Genshin Impact, Honkai: Star Rail).

Security & anti-cheat safety:
* **Disabled by default** behind ``BUILTIN_MANIFESTS["hoyolab"]`` (``network:hoyolab``).
* **Zero contact with game executables or ``HoYoKProtect``** — strictly HTTPS
  GET calls against HoYoLAB's public Battle Chronicle web endpoints.
* Session cookies (``hoyolab_ltuid``, ``hoyolab_ltoken``) live only in Windows
  Credential Manager or environment variables (never saved to SQLite or JSON).
* Honest scope: HoYoLAB exposes account summary stats (Inter-Knot / Adventure
  Rank / Trailblaze level, total in-game achievement count, roster, active days)
  — not individual achievement IDs.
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
_GENSHIN_INDEX_URL = "https://bbs-api-os.hoyolab.com/game_record/genshin/api/index"
_HSR_INDEX_URL = "https://bbs-api-os.hoyolab.com/game_record/hkrpg/api/index"
_HOYOLAB_OS_SALT = "6s25k4kxs0p5owphg5vr512fdabbux4v"
STATE_FILENAME = "hoyolab_zzz.json"
MULTI_STATE_FILENAME = "hoyolab_chronicle.json"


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
    nickname_hint: str | None = None,
    level_hint: int | None = None,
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
    nickname = (nickname_hint or "").strip()
    ik_level = int(level_hint or 0)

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


@dataclass(frozen=True)
class HoyoLabGenshinSummary:
    uid: str
    server: str
    nickname: str
    adventure_rank: int
    achievement_count: int
    active_days: int
    characters_count: int
    spiral_abyss: str
    chests_count: int
    synced_at: str


@dataclass(frozen=True)
class HoyoLabHsrSummary:
    uid: str
    server: str
    nickname: str
    trailblaze_level: int
    achievement_count: int
    active_days: int
    characters_count: int
    forgotten_hall: str
    synced_at: str


def _hoyolab_multi_path(data_dir: Path) -> Path:
    return data_dir / MULTI_STATE_FILENAME


def _build_hoyo_http(ltuid: str, ltoken: str, fetcher: HttpFetcher | None) -> tuple[str, HttpFetcher]:
    clean_uid_cookie = (ltuid or "").strip()
    clean_tok_cookie = (ltoken or "").strip()
    if not clean_uid_cookie or not clean_tok_cookie:
        raise AdapterError(
            "HoYoLAB cookies not configured — sign in with HoYoLAB under Manage & Sync first."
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
    return clean_uid_cookie, http


def load_hoyolab_all_state(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Return cached Battle Chronicle summaries for ZZZ, Genshin Impact, and Honkai: Star Rail."""
    out: dict[str, dict[str, Any]] = {
        "zzz": load_hoyolab_zzz_state(data_dir),
        "genshin": {
            "uid": "",
            "server": "",
            "nickname": "",
            "adventure_rank": 0,
            "achievement_count": 0,
            "active_days": 0,
            "characters_count": 0,
            "spiral_abyss": "",
            "chests_count": 0,
            "synced_at": None,
        },
        "hsr": {
            "uid": "",
            "server": "",
            "nickname": "",
            "trailblaze_level": 0,
            "achievement_count": 0,
            "active_days": 0,
            "characters_count": 0,
            "forgotten_hall": "",
            "synced_at": None,
        },
    }
    p = _hoyolab_multi_path(data_dir)
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for gk in ("genshin", "hsr"):
                    if isinstance(raw.get(gk), dict):
                        for k in out[gk]:
                            if k in raw[gk]:
                                out[gk][k] = raw[gk][k]
        except (OSError, json.JSONDecodeError):
            pass
    return out


def _save_hoyolab_multi_game(data_dir: Path, game_key: str, payload: dict[str, Any]) -> None:
    p = _hoyolab_multi_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    cur: dict[str, Any] = {}
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cur = raw
        except (OSError, json.JSONDecodeError):
            pass
    cur[game_key] = payload
    p.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")


def _parse_genshin_from_card_and_index(
    card: dict[str, Any], idx_data: dict[str, Any], synced_at: str
) -> HoyoLabGenshinSummary:
    stats = idx_data.get("stats") if isinstance(idx_data.get("stats"), dict) else {}
    role = idx_data.get("role") if isinstance(idx_data.get("role"), dict) else {}
    chests = sum(
        int(stats.get(k) or 0)
        for k in (
            "common_chest_number",
            "exquisite_chest_number",
            "precious_chest_number",
            "luxurious_chest_number",
            "magic_chest_number",
        )
    )
    return HoyoLabGenshinSummary(
        uid=str(card.get("game_role_id") or card.get("game_uid") or "").strip(),
        server=str(card.get("region") or "").strip(),
        nickname=str(role.get("nickname") or card.get("nickname") or "").strip(),
        adventure_rank=int(role.get("level") or card.get("level") or 0),
        achievement_count=int(stats.get("achievement_number") or 0),
        active_days=int(stats.get("active_day_number") or 0),
        characters_count=int(stats.get("avatar_number") or len(idx_data.get("avatars") or [])),
        spiral_abyss=str(stats.get("spiral_abyss") or "").strip(),
        chests_count=chests,
        synced_at=synced_at,
    )


def _parse_hsr_from_card_and_index(
    card: dict[str, Any], idx_data: dict[str, Any], synced_at: str
) -> HoyoLabHsrSummary:
    stats = idx_data.get("stats") if isinstance(idx_data.get("stats"), dict) else {}
    return HoyoLabHsrSummary(
        uid=str(card.get("game_role_id") or card.get("game_uid") or "").strip(),
        server=str(card.get("region") or "").strip(),
        nickname=str(card.get("nickname") or "").strip(),
        trailblaze_level=int(card.get("level") or 0),
        achievement_count=int(stats.get("achievement_num") or 0),
        active_days=int(stats.get("active_days") or 0),
        characters_count=int(stats.get("avatar_num") or len(idx_data.get("avatar_list") or [])),
        forgotten_hall=str(stats.get("abyss_process") or "").strip(),
        synced_at=synced_at,
    )


def sync_hoyolab_all_summaries(
    *,
    data_dir: Path,
    ltuid: str,
    ltoken: str,
    fetcher: HttpFetcher | None = None,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Sync Battle Chronicle summaries for all HoYo games present on the account (ZZZ, Genshin, HSR)."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["hoyolab"],
        data_dir=data_dir,
        required_permission="network:hoyolab",
    )
    clean_uid_cookie, http = _build_hoyo_http(ltuid, ltoken, fetcher)
    card_url = f"{_CARD_URL}?{urlencode({'uid': clean_uid_cookie})}"
    card_data = _hoyo_get(card_url, http)
    card_list = card_data.get("list")
    if not isinstance(card_list, list) or not card_list:
        raise AdapterError("No games found on this HoYoLAB Battle Chronicle account.")

    now_iso = to_iso(clock())
    synced: dict[str, Any] = {}
    nickname = ""

    # 1. Zenless Zone Zero (game_id=8)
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
    if zzz_cards:
        best_z = max(zzz_cards, key=lambda r: int(r.get("level") or 0))
        z_uid = str(best_z.get("game_role_id") or best_z.get("game_uid") or "").strip()
        z_srv = str(best_z.get("region") or "").strip()
        if z_uid and z_srv:
            try:
                z_sum = sync_hoyolab_zzz_summary(
                    data_dir=data_dir,
                    ltuid=ltuid,
                    ltoken=ltoken,
                    uid=z_uid,
                    server=z_srv,
                    nickname_hint=str(best_z.get("nickname") or "").strip() or None,
                    level_hint=int(best_z.get("level") or 0),
                    fetcher=http,
                    clock=clock,
                )
                synced["zzz"] = z_sum.__dict__
                nickname = nickname or z_sum.nickname
            except AdapterError:
                pass

    # 2. Genshin Impact (game_id=2)
    gi_cards = [
        c
        for c in card_list
        if isinstance(c, dict)
        and (
            int(c.get("game_id") or 0) == 2
            or "genshin" in str(c.get("game_name") or "").lower()
            or str(c.get("region") or "").startswith("os_")
        )
    ]
    if gi_cards:
        best_g = max(gi_cards, key=lambda r: int(r.get("level") or 0))
        g_uid = str(best_g.get("game_role_id") or best_g.get("game_uid") or "").strip()
        g_srv = str(best_g.get("region") or "").strip()
        if g_uid and g_srv:
            try:
                idx_url = f"{_GENSHIN_INDEX_URL}?{urlencode({'role_id': g_uid, 'server': g_srv})}"
                g_sum = _parse_genshin_from_card_and_index(best_g, _hoyo_get(idx_url, http), now_iso)
                _save_hoyolab_multi_game(data_dir, "genshin", g_sum.__dict__)
                synced["genshin"] = g_sum.__dict__
                nickname = nickname or g_sum.nickname
            except AdapterError:
                pass

    # 3. Honkai: Star Rail (game_id=6)
    hsr_cards = [
        c
        for c in card_list
        if isinstance(c, dict)
        and (
            int(c.get("game_id") or 0) == 6
            or "star rail" in str(c.get("game_name") or "").lower()
            or "prod_official_" in str(c.get("region") or "").lower()
        )
    ]
    if hsr_cards:
        best_h = max(hsr_cards, key=lambda r: int(r.get("level") or 0))
        h_uid = str(best_h.get("game_role_id") or best_h.get("game_uid") or "").strip()
        h_srv = str(best_h.get("region") or "").strip()
        if h_uid and h_srv:
            try:
                idx_url = f"{_HSR_INDEX_URL}?{urlencode({'role_id': h_uid, 'server': h_srv})}"
                h_sum = _parse_hsr_from_card_and_index(best_h, _hoyo_get(idx_url, http), now_iso)
                _save_hoyolab_multi_game(data_dir, "hsr", h_sum.__dict__)
                synced["hsr"] = h_sum.__dict__
                nickname = nickname or h_sum.nickname
            except AdapterError:
                pass

    if not synced:
        raise AdapterError(
            "No Zenless Zone Zero, Genshin Impact, or Honkai: Star Rail Battle Chronicle found on this account."
        )
    return {
        "nickname": nickname,
        "games_synced": list(synced.keys()),
        "summaries": load_hoyolab_all_state(data_dir),
    }
