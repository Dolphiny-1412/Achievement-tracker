"""Read-only PlayStation Network (PSN) trophy adapter (Layer 3, disabled by default).

Supports two paths:
1. **Live sync via user-supplied NPSSO cookie** (unofficial Sony Trophy v1 API,
   same pattern used by Playnite / PSNAWP):
   - User signs in on playstation.com in their own browser and copies their
     64-character NPSSO from ``https://ca.account.sony.com/api/v1/ssocookie``.
   - Saved in ``PSN_NPSSO`` or Windows Credential Manager (never in the repo;
     the tracker never asks for your PSN password).
   - Strictly read-only, HTTPS-only, host-allowlisted to Sony's auth & trophy
     endpoints, disabled by default behind the ``psn`` plugin manifest.
2. **Offline JSON file import** (:func:`import_psn_json_file`):
   - Imports PSN games and trophies from a local JSON file with zero Sony auth
     or network access.

Cross-progression & console-only games:
* When syncing a PSN title (e.g. ``Zenless Zone Zero``), the adapter first
  checks ``game_external_ids(platform='psn')`` and then ``find_game(title)`` so
  cross-progression games unify cleanly with your existing PC game (keeping PC
  playtime + Layer 1 rules alongside official PSN trophies).
* PlayStation-only games not present on PC are created cleanly with zero
  executable rules.
"""

from __future__ import annotations

import concurrent.futures
import difflib
import gzip
import json
import os
import re
import sqlite3
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import parse_qs, urlencode, urlsplit

from ..db import transaction
from ..plugins import BUILTIN_MANIFESTS, ImportedAchievement, require_plugin_enabled
from ..registry import (
    add_game,
    find_game_by_external_id,
    find_game_loose,
    set_external_id,
)
from ..timeutil import Clock, utc_now
from ..unlocks import record_imported_achievements
from . import AdapterError

PSN_AUTH_HOST = "ca.account.sony.com"
PSN_TROPHY_HOST = "m.np.playstation.com"
PSN_ALLOWED_HOSTS = frozenset({PSN_AUTH_HOST, PSN_TROPHY_HOST})

_AUTHORIZE_URL = f"https://{PSN_AUTH_HOST}/api/authz/v3/oauth/authorize"
_TOKEN_URL = f"https://{PSN_AUTH_HOST}/api/authz/v3/oauth/token"
_TROPHY_BASE = f"https://{PSN_TROPHY_HOST}/api/trophy/v1"
_SEARCH_URL = f"https://{PSN_TROPHY_HOST}/api/search/v1/universalSearch"
_FRIENDS_URL = f"https://{PSN_TROPHY_HOST}/api/userProfile/v1/internal/users/me/friends"
_BASIC_PRESENCE_URL = (
    f"https://{PSN_TROPHY_HOST}/api/userProfile/v1/internal/users/me/basicPresences?type=primary"
)
PSN_LOOKUP_CONFIG_FILE = "psn_lookup.json"
_PSN_HANDLE_RE = re.compile(r"^[A-Za-z0-9_-]{3,16}$")
_PSN_TITLE_ID_RE = re.compile(r"(?:PPSA|CUSA)\d{5}_\d{2}")
_PSN_PUNCT_RE = re.compile(r"[^a-z0-9]+")
_PSN_SEQUEL_RE = re.compile(r"\b(?:\d+|ii|iii|iv|v|vi|vii|viii|ix|x)\b")

# Public PlayStation mobile client OAuth parameters (same as psn-api / PSNAWP).
_PSN_CLIENT_ID = "09515159-7237-4370-9b40-3806e67c0891"
_PSN_REDIRECT_URI = "com.scee.psxandroid.scecompcall://redirect"
_PSN_BASIC_AUTH = "MDk1MTUxNTktNzIzNy00MzcwLTliNDAtMzgwNmU2N2MwODkxOnVjUGprYTV0bnRCMktxc1A="
_PSN_SCOPE = "psn:mobile.v2.core psn:clientapp"

VALID_GRADES = frozenset({"bronze", "silver", "gold", "platinum"})


@dataclass(frozen=True)
class PsnHttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes


class PsnTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        follow_redirects: bool = True,
        timeout: float = 15.0,
    ) -> PsnHttpResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Stop redirects immediately so custom-scheme Location headers are preserved."""

    def http_error_302(self, req, fp, code, msg, headers):
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class UrllibPsnTransport:
    """Stdlib HTTPS transport strictly locked to Sony auth & trophy hosts."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        follow_redirects: bool = True,
        timeout: float = 15.0,
    ) -> PsnHttpResponse:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in PSN_ALLOWED_HOSTS:
            raise AdapterError(f"refusing PSN request to disallowed host: {parts.hostname!r}")
        req = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={
                "User-Agent": "AchievementTracker/0.1 (read-only)",
                **(dict(headers) if headers else {}),
            },
        )
        opener = (
            urllib.request.build_opener()
            if follow_redirects
            else urllib.request.build_opener(_NoRedirect)
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return PsnHttpResponse(int(resp.status), hdrs, resp.read(2 * 1024 * 1024))
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            data = exc.read(256 * 1024) if exc.fp else b""
            return PsnHttpResponse(int(exc.code), hdrs, data)
        except urllib.error.URLError as exc:
            raise AdapterError(f"PSN network request failed: {exc.reason}") from exc
        except (TimeoutError, OSError) as exc:
            raise AdapterError(f"PSN network request failed: {exc}") from exc


@dataclass(frozen=True)
class PsnTitle:
    np_communication_id: str
    name: str
    platform: str  # e.g. "PS5", "PS4", "PS3"
    np_service_name: str  # "trophy2" for PS5, "trophy" for PS3/PS4/Vita
    icon_url: str | None = None


@dataclass(frozen=True)
class PsnSyncSummary:
    games_synced: int
    games_created: int
    games_linked_existing: int
    trophies_seen: int
    newly_unlocked: int
    already_unlocked: int


def _parse_psn_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        try:
            return datetime.fromisoformat(text[:-1]).replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _clean_grade(raw: Any) -> str | None:
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in VALID_GRADES:
            return low
    return None


def _json_obj(resp: PsnHttpResponse) -> dict[str, Any]:
    raw = resp.body
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError as exc:
            raise AdapterError(f"PSN returned invalid gzip payload (HTTP {resp.status})") from exc
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise AdapterError(f"PSN returned non-JSON response (HTTP {resp.status})") from exc
    if not isinstance(data, dict):
        raise AdapterError(f"PSN returned unexpected payload (HTTP {resp.status})")
    return data


# -- Live NPSSO OAuth + Trophy v1 client --------------------------------------


def _extract_npsso(raw: str) -> str:
    """Accept either a bare 64-char NPSSO or the JSON object from ssocookie."""
    clean = raw.strip()
    if clean.startswith("{"):
        try:
            obj = json.loads(clean)
            if isinstance(obj, dict) and isinstance(obj.get("npsso"), str):
                clean = obj["npsso"].strip()
        except json.JSONDecodeError:
            pass
    return clean.strip("\"' \t\r\n")


def exchange_npsso_for_access_token(
    npsso: str, *, transport: PsnTransport | None = None
) -> str:
    """Exchange a user-supplied 64-char NPSSO cookie for a short-lived Bearer token."""
    clean = _extract_npsso(npsso)
    if len(clean) < 16:
        raise AdapterError(
            "PSN NPSSO token is missing or too short (obtain from ca.account.sony.com/api/v1/ssocookie)"
        )
    http = transport or UrllibPsnTransport()

    # Step 1: Exchange NPSSO cookie for OAuth access code via 302 Location header
    auth_query = urlencode(
        {
            "access_type": "offline",
            "client_id": _PSN_CLIENT_ID,
            "redirect_uri": _PSN_REDIRECT_URI,
            "response_type": "code",
            "scope": _PSN_SCOPE,
        }
    )
    auth_resp = http.request(
        "GET",
        f"{_AUTHORIZE_URL}?{auth_query}",
        headers={"Cookie": f"npsso={clean}"},
        follow_redirects=False,
    )
    location = auth_resp.headers.get("location") or ""
    loc_query = parse_qs(urlsplit(location).query)
    code_values = loc_query.get("code")
    if not code_values:
        err_bits = [
            f"{k}={loc_query[k][0]}"
            for k in ("error", "error_code", "error_description")
            if k in loc_query and loc_query[k]
        ]
        detail = f" ({', '.join(err_bits)})" if err_bits else f" (HTTP {auth_resp.status})"
        raise AdapterError(
            f"PSN NPSSO expired or invalid{detail}; "
            "sign in on playstation.com and copy a fresh 64-char token from ca.account.sony.com/api/v1/ssocookie"
        )

    # Step 2: Exchange access code for Bearer access token
    form = urlencode(
        {
            "code": code_values[0],
            "redirect_uri": _PSN_REDIRECT_URI,
            "grant_type": "authorization_code",
            "token_format": "jwt",
        }
    ).encode("utf-8")
    tok_resp = http.request(
        "POST",
        _TOKEN_URL,
        headers={
            "Authorization": f"Basic {_PSN_BASIC_AUTH}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        body=form,
    )
    if tok_resp.status != 200:
        raise AdapterError(f"PSN token exchange failed (HTTP {tok_resp.status})")
    token = _json_obj(tok_resp).get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise AdapterError("PSN token response did not include access_token")
    return token.strip()


def fetch_psn_titles(
    access_token: str,
    *,
    account_id: str = "me",
    transport: PsnTransport | None = None,
) -> list[PsnTitle]:
    """Fetch all PlayStation trophy titles for the authenticated account."""
    http = transport or UrllibPsnTransport()
    titles: list[PsnTitle] = []
    offset: int | None = 0
    while offset is not None:
        url = f"{_TROPHY_BASE}/users/{account_id}/trophyTitles?{urlencode({'limit': 100, 'offset': offset})}"
        resp = http.request("GET", url, headers={"Authorization": f"Bearer {access_token}"})
        if resp.status in (401, 403):
            raise AdapterError(f"PSN rejected access token (HTTP {resp.status})")
        if resp.status != 200:
            raise AdapterError(f"PSN trophyTitles failed (HTTP {resp.status})")
        data = _json_obj(resp)
        for entry in data.get("trophyTitles") or []:
            if not isinstance(entry, dict):
                continue
            np_id = str(entry.get("npCommunicationId") or "").strip()
            name = str(entry.get("trophyTitleName") or "").strip()
            if not np_id or not name:
                continue
            plat = str(entry.get("trophyTitlePlatform") or "PS").strip()
            service = str(entry.get("npServiceName") or ("trophy2" if "PS5" in plat.upper() else "trophy"))
            icon = entry.get("trophyTitleIconUrl")
            titles.append(
                PsnTitle(
                    np_communication_id=np_id,
                    name=name,
                    platform=plat,
                    np_service_name=service,
                    icon_url=str(icon).strip() if isinstance(icon, str) and icon.strip() else None,
                )
            )
        next_off = data.get("nextOffset")
        offset = int(next_off) if isinstance(next_off, int) and next_off > offset else None
    return titles


def fetch_psn_trophy_groups(
    access_token: str,
    np_communication_id: str,
    *,
    np_service_name: str,
    transport: PsnTransport | None = None,
) -> dict[str, str]:
    """Fetch official PSN trophy group names (``'default'`` -> Base Game, ``'001'`` -> DLC/Chapter)."""
    http = transport or UrllibPsnTransport()
    hdrs = {"Authorization": f"Bearer {access_token}", "Accept-Language": "en-US"}
    url = (
        f"{_TROPHY_BASE}/npCommunicationIds/{np_communication_id}"
        f"/trophyGroups?{urlencode({'npServiceName': np_service_name})}"
    )
    try:
        resp = http.request("GET", url, headers=hdrs)
    except AdapterError:
        return {}
    if resp.status != 200:
        return {}
    try:
        doc = _json_obj(resp)
    except AdapterError:
        return {}
    out: dict[str, str] = {}
    for grp in doc.get("trophyGroups") or []:
        if not isinstance(grp, dict):
            continue
        gid_s = str(grp.get("trophyGroupId") or "").strip()
        gname = str(grp.get("trophyGroupName") or "").strip()
        if gid_s:
            out[gid_s] = "Base Game" if gid_s.lower() == "default" else (gname or f"DLC {gid_s}")
    return out


def _group_meta_for_trophy(entry: Mapping[str, Any], group_names: Mapping[str, str]) -> tuple[str | None, str | None, bool]:
    raw_gid = str(entry.get("trophyGroupId") or "").strip()
    if not raw_gid:
        return (None, None, False)
    if raw_gid.lower() == "default":
        return ("default", "Base Game", False)
    return (raw_gid, group_names.get(raw_gid) or f"DLC {raw_gid}", True)


def fetch_psn_trophies_for_title(
    access_token: str,
    title: PsnTitle,
    *,
    account_id: str = "me",
    transport: PsnTransport | None = None,
) -> list[ImportedAchievement]:
    """Fetch trophy definitions + user earned timestamps for one PSN title."""
    http = transport or UrllibPsnTransport()
    hdrs = {"Authorization": f"Bearer {access_token}", "Accept-Language": "en-US"}
    svc_q = urlencode({"npServiceName": title.np_service_name})

    def_url = (
        f"{_TROPHY_BASE}/npCommunicationIds/{title.np_communication_id}"
        f"/trophyGroups/all/trophies?{svc_q}"
    )
    user_url = (
        f"{_TROPHY_BASE}/users/{account_id}/npCommunicationIds/{title.np_communication_id}"
        f"/trophyGroups/all/trophies?{svc_q}"
    )

    def_resp = http.request("GET", def_url, headers=hdrs)
    if def_resp.status != 200:
        raise AdapterError(
            f"PSN trophy definitions failed for {title.name!r} (HTTP {def_resp.status})"
        )
    user_resp = http.request("GET", user_url, headers=hdrs)
    if user_resp.status != 200:
        raise AdapterError(
            f"PSN user trophies failed for {title.name!r} (HTTP {user_resp.status})"
        )

    defs_by_id: dict[str, dict[str, Any]] = {}
    for entry in _json_obj(def_resp).get("trophies") or []:
        if isinstance(entry, dict) and entry.get("trophyId") is not None:
            defs_by_id[str(entry["trophyId"])] = entry

    earned_by_id: dict[str, dict[str, Any]] = {}
    for entry in _json_obj(user_resp).get("trophies") or []:
        if isinstance(entry, dict) and entry.get("trophyId") is not None:
            earned_by_id[str(entry["trophyId"])] = entry

    group_names = fetch_psn_trophy_groups(
        access_token,
        title.np_communication_id,
        np_service_name=title.np_service_name,
        transport=http,
    )
    items: list[ImportedAchievement] = []
    all_ids = sorted(set(defs_by_id.keys()) | set(earned_by_id.keys()), key=lambda x: (len(x), x))
    for tid in all_ids:
        d = defs_by_id.get(tid, {})
        u = earned_by_id.get(tid, {})
        name = str(d.get("trophyName") or f"Trophy #{tid}").strip()
        raw_desc = d.get("trophyDetail")
        desc = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
        grade = _clean_grade(d.get("trophyType") or u.get("trophyType"))
        raw_icon = d.get("trophyIconUrl")
        icon_url = str(raw_icon).strip() if isinstance(raw_icon, str) and raw_icon.strip() else None
        achieved = bool(u.get("earned"))
        unlocked_at = _parse_psn_iso(u.get("earnedDateTime")) if achieved else None
        is_hidden = bool(d.get("trophyHidden") or u.get("trophyHidden"))
        grp_id, grp_name, is_dlc = _group_meta_for_trophy(d, group_names)
        raw_rate = u.get("trophyEarnedRate")
        rarity_percent: float | None = None
        if raw_rate is not None and not isinstance(raw_rate, bool):
            try:
                parsed_rate = round(float(raw_rate), 2)
                if 0.0 <= parsed_rate <= 100.0:
                    rarity_percent = parsed_rate
            except (TypeError, ValueError):
                rarity_percent = None
        items.append(
            ImportedAchievement(
                key=f"psn_{title.np_communication_id}_{tid}",
                title=name,
                description=desc,
                achieved=achieved,
                unlocked_at=unlocked_at,
                payload={
                    "psn_np_communication_id": title.np_communication_id,
                    "psn_trophy_id": tid,
                    "psn_platform": title.platform,
                },
                platform="psn",
                grade=grade,
                icon_url=icon_url,
                is_hidden=is_hidden,
                rarity_percent=rarity_percent,
                group_id=grp_id,
                group_name=grp_name,
                is_dlc=is_dlc,
            )
        )
    return items


_NP_ID_RE = re.compile(r"^[A-Z0-9_]{6,32}$")


def normalize_np_communication_id(raw: str) -> str:
    """Normalize a PSN ``npCommunicationId`` (e.g. ``NPWR-15587_00`` -> ``NPWR15587_00``)."""
    clean = raw.strip().upper().replace("-", "")
    if clean and "_" not in clean and clean.startswith("NPWR") and len(clean) == 9:
        clean = f"{clean}_00"
    if not _NP_ID_RE.match(clean):
        raise ValueError(f"invalid PSN npCommunicationId: {raw!r} (expected e.g. NPWR15587_00)")
    return clean


def fetch_psn_trophy_catalog_only(
    access_token: str,
    np_communication_id: str,
    *,
    np_service_name: str | None = None,
    psn_platform: str | None = None,
    transport: PsnTransport | None = None,
) -> tuple[str, list[ImportedAchievement]]:
    """Fetch official global PSN trophy definitions & icons for ANY game (no console ownership needed).

    Tries ``trophy2`` (PS5) first and automatically falls back to ``trophy`` (PS4/PS3/Vita)
    when ``np_service_name`` is omitted.
    """
    np_id = normalize_np_communication_id(np_communication_id)
    http = transport or UrllibPsnTransport()
    hdrs = {"Authorization": f"Bearer {access_token}", "Accept-Language": "en-US"}
    services = [np_service_name.strip()] if np_service_name and np_service_name.strip() else ["trophy2", "trophy"]

    last_status = 0
    resolved_svc = services[0]
    def_data: dict[str, Any] | None = None
    for svc in services:
        url = (
            f"{_TROPHY_BASE}/npCommunicationIds/{np_id}"
            f"/trophyGroups/all/trophies?{urlencode({'npServiceName': svc})}"
        )
        resp = http.request("GET", url, headers=hdrs)
        last_status = resp.status
        if resp.status == 200:
            resolved_svc = svc
            def_data = _json_obj(resp)
            break
        if resp.status in (401, 403):
            raise AdapterError(f"PSN rejected access token (HTTP {resp.status})")
    if def_data is None:
        raise AdapterError(f"PSN trophy catalog not found for {np_id} (HTTP {last_status})")

    plat_label = (psn_platform or ("PS5" if resolved_svc == "trophy2" else "PS4")).strip()
    group_names = fetch_psn_trophy_groups(
        access_token, np_id, np_service_name=resolved_svc, transport=http
    )
    items: list[ImportedAchievement] = []
    for entry in def_data.get("trophies") or []:
        if not isinstance(entry, dict) or entry.get("trophyId") is None:
            continue
        tid = str(entry["trophyId"])
        name = str(entry.get("trophyName") or f"Trophy #{tid}").strip()
        raw_desc = entry.get("trophyDetail")
        desc = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
        grade = _clean_grade(entry.get("trophyType"))
        raw_icon = entry.get("trophyIconUrl")
        icon_url = str(raw_icon).strip() if isinstance(raw_icon, str) and raw_icon.strip() else None
        is_hidden = bool(entry.get("trophyHidden"))
        grp_id, grp_name, is_dlc = _group_meta_for_trophy(entry, group_names)
        items.append(
            ImportedAchievement(
                key=f"psn_{np_id}_{tid}",
                title=name,
                description=desc,
                achieved=False,
                unlocked_at=None,
                payload={
                    "psn_np_communication_id": np_id,
                    "psn_trophy_id": tid,
                    "psn_platform": plat_label,
                },
                platform="psn",
                grade=grade,
                icon_url=icon_url,
                is_hidden=is_hidden,
                group_id=grp_id,
                group_name=grp_name,
                is_dlc=is_dlc,
            )
        )
    return resolved_svc, items


def sync_psn_catalog_for_game(
    conn: sqlite3.Connection,
    *,
    game_id: int,
    np_communication_id: str,
    npsso: str,
    data_dir: Path,
    np_service_name: str | None = None,
    psn_platform: str | None = None,
    transport: PsnTransport | None = None,
    clock: Clock = utc_now,
) -> tuple[str, str, int]:
    """Attach a global PSN trophy catalog to an existing game (returns ``(np_id, svc, defs_seen)``)."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    np_id = normalize_np_communication_id(np_communication_id)
    token = exchange_npsso_for_access_token(npsso, transport=transport)
    resolved_svc, items = fetch_psn_trophy_catalog_only(
        token,
        np_id,
        np_service_name=np_service_name,
        psn_platform=psn_platform,
        transport=transport,
    )
    plat_label = (psn_platform or ("PS5" if resolved_svc == "trophy2" else "PS4")).strip()
    with transaction(conn):
        set_external_id(
            conn,
            game_id,
            "psn",
            np_id,
            extra={"psn_platform": plat_label, "np_service_name": resolved_svc},
            clock=clock,
        )
        res = record_imported_achievements(
            conn,
            game_id=game_id,
            items=items,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
            clock=clock,
        )
    return np_id, resolved_svc, res.definitions_seen


def _norm_psn_title(raw: str) -> str:
    s = (
        raw.replace("™", "")
        .replace("®", "")
        .replace("©", "")
        .replace("\u2019", "")
        .replace("\u2018", "")
        .replace("'", "")
        .strip()
    )
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    return _PSN_PUNCT_RE.sub(" ", s.casefold()).strip()


def _psn_title_matches(want: str, cand: str) -> bool:
    wn = _norm_psn_title(want)
    cn = _norm_psn_title(cand)
    if not wn or not cn:
        return False
    if wn == cn:
        return True
    if _PSN_SEQUEL_RE.findall(wn) != _PSN_SEQUEL_RE.findall(cn):
        return False
    if len(wn) >= 5 and (wn in cn or cn in wn):
        return True
    return len(wn) >= 5 and difflib.SequenceMatcher(None, wn, cn).ratio() >= 0.85


def load_psn_lookup_handles(data_dir: Path) -> list[str]:
    """Read optional user-configured public PSN Online IDs for automatic NPWR lookup."""
    path = data_dir / PSN_LOOKUP_CONFIG_FILE
    if not path.is_file():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    raw = doc.get("lookup_handles") if isinstance(doc, dict) else []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        clean = item.strip()
        if _PSN_HANDLE_RE.match(clean) and clean.casefold() not in seen:
            seen.add(clean.casefold())
            out.append(clean)
    return out[:20]


def save_psn_lookup_handles(data_dir: Path, handles: Sequence[str]) -> list[str]:
    """Validate and atomically persist optional public PSN Online IDs in ``<data_dir>/psn_lookup.json``."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in handles:
        if not isinstance(item, str):
            continue
        h = item.strip()
        if not h:
            continue
        if not _PSN_HANDLE_RE.match(h):
            raise ValueError(f"invalid PSN Online ID {h!r} (3-16 letters, numbers, '-' or '_')")
        if h.casefold() not in seen:
            seen.add(h.casefold())
            cleaned.append(h)
        if len(cleaned) >= 20:
            break
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / PSN_LOOKUP_CONFIG_FILE
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps({"lookup_handles": cleaned}, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return cleaned


def search_psn_store_title_ids(
    access_token: str,
    title: str,
    *,
    regions: Sequence[str] = ("US", "GB"),
    transport: PsnTransport | None = None,
) -> list[str]:
    """Search Sony's PlayStation Store via ``universalSearch`` to find ``PPSA``/``CUSA`` IDs."""
    http = transport or UrllibPsnTransport()
    hdrs = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept-Language": "en-US",
    }
    clean_query = title.replace("™", "").replace("®", "").replace("©", "").strip()
    if not clean_query:
        return []
    tids: list[str] = []
    for cc in regions:
        payload = json.dumps(
            {
                "age": 25,
                "countryCode": cc,
                "languageCode": "en",
                "searchTerm": clean_query,
                "domainRequests": [{"domain": "MobileGames", "pagination": {"pageSize": 5}}],
            }
        ).encode("utf-8")
        try:
            resp = http.request("POST", _SEARCH_URL, headers=hdrs, body=payload)
        except AdapterError:
            continue
        if resp.status != 200:
            continue
        try:
            data = _json_obj(resp)
        except AdapterError:
            continue
        results = (data.get("domainResponses") or [{}])[0].get("results") or []
        for entry in results:
            if not isinstance(entry, dict):
                continue
            meta = entry.get("conceptMetadata") or {}
            if not isinstance(meta, dict):
                continue
            cand_name = str(meta.get("nameEn") or meta.get("name") or "")
            if not _psn_title_matches(clean_query, cand_name):
                continue
            for tid in _PSN_TITLE_ID_RE.findall(json.dumps(meta)):
                if tid not in tids:
                    tids.append(tid)
            if tids:
                break
    return tids


def fetch_psn_friend_account_ids(
    access_token: str,
    *,
    limit: int = 30,
    transport: PsnTransport | None = None,
) -> list[str]:
    """Fetch numeric PSN account IDs from the authenticated user's friends list."""
    http = transport or UrllibPsnTransport()
    hdrs = {"Authorization": f"Bearer {access_token}", "Accept-Language": "en-US"}
    url = f"{_FRIENDS_URL}?{urlencode({'limit': max(1, min(limit, 100))})}"
    try:
        resp = http.request("GET", url, headers=hdrs)
    except AdapterError:
        return []
    if resp.status != 200:
        return []
    try:
        data = _json_obj(resp)
    except AdapterError:
        return []
    friends = data.get("friends") or []
    return [str(x).strip() for x in friends if isinstance(x, (str, int)) and str(x).strip()][:limit]


def resolve_psn_online_id(
    access_token: str,
    online_id: str,
    *,
    transport: PsnTransport | None = None,
) -> str | None:
    """Resolve a public PSN Online ID handle to its numeric PSN ``accountId``."""
    http = transport or UrllibPsnTransport()
    hdrs = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept-Language": "en-US",
    }
    payload = json.dumps(
        {
            "age": 25,
            "countryCode": "US",
            "languageCode": "en",
            "searchTerm": online_id.strip(),
            "domainRequests": [{"domain": "SocialAllAccounts", "pagination": {"pageSize": 5}}],
        }
    ).encode("utf-8")
    try:
        resp = http.request("POST", _SEARCH_URL, headers=hdrs, body=payload)
    except AdapterError:
        return None
    if resp.status != 200:
        return None
    try:
        data = _json_obj(resp)
    except AdapterError:
        return None
    results = (data.get("domainResponses") or [{}])[0].get("results") or []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        sm = entry.get("socialMetadata") or {}
        if str(sm.get("onlineId") or "").casefold() == online_id.strip().casefold():
            aid = sm.get("accountId")
            if aid is not None and str(aid).strip():
                return str(aid).strip()
    return None


def fetch_psn_my_online_id(
    npsso: str,
    *,
    transport: PsnTransport | None = None,
) -> str | None:
    """Resolve the signed-in PSN user's public Online ID using their NPSSO token (best-effort)."""
    if not npsso or not npsso.strip():
        return None
    http = transport or UrllibPsnTransport()
    try:
        token = exchange_npsso_for_access_token(npsso, transport=http)
    except AdapterError:
        return None
    hdrs = {"Authorization": f"Bearer {token}", "Accept-Language": "en-US"}
    for url in (
        f"https://{PSN_TROPHY_HOST}/api/userProfile/v1/internal/users/me/profiles",
        f"https://{PSN_TROPHY_HOST}/api/account/v1/my/accounts/me",
    ):
        try:
            resp = http.request("GET", url, headers=hdrs)
            if resp.status != 200:
                continue
            data = _json_obj(resp)
            oid = str(data.get("onlineId") or "").strip()
            if oid:
                return oid
        except AdapterError:
            continue
    return None


def resolve_np_communication_id_for_title(
    access_token: str,
    title: str,
    *,
    data_dir: Path,
    extra_handles: Sequence[str] = (),
    transport: PsnTransport | None = None,
) -> tuple[str, str, str] | None:
    """Auto-resolve a game title to ``(np_communication_id, np_service_name, psn_platform)``.

    1. Searches Sony's PlayStation Store for ``PPSA``/``CUSA`` title IDs.
    2. Translates those title IDs via Sony's ``trophyTitles?npTitleIds=...`` endpoint across:
       - the user's own PSN account (``me``)
       - optional user-configured public lookup handles from ``<data_dir>/psn_lookup.json``
       - the user's PSN friends list (up to 30 friends)
    """
    http = transport or UrllibPsnTransport()
    tids = search_psn_store_title_ids(access_token, title, transport=http)
    if not tids:
        return None

    hdrs = {"Authorization": f"Bearer {access_token}", "Accept-Language": "en-US"}
    # Sony accepts up to 5 npTitleIds per query; check top 10 for user/handles and top 5 for friends.
    chunks_full = [tids[i : i + 5] for i in range(0, min(len(tids), 10), 5)]
    chunks_fast = chunks_full[:1]

    def _probe_account(account_id: str, chunk_list: list[list[str]]) -> tuple[str, str, str] | None:
        for ch in chunk_list:
            url = (
                f"{_TROPHY_BASE}/users/{account_id}/titles/trophyTitles?"
                + urlencode({"npTitleIds": ",".join(ch)})
            )
            try:
                resp = http.request("GET", url, headers=hdrs)
            except AdapterError:
                continue
            if resp.status != 200:
                continue
            try:
                data = _json_obj(resp)
            except AdapterError:
                continue
            for t in data.get("titles") or []:
                if not isinstance(t, dict):
                    continue
                for tt in t.get("trophyTitles") or []:
                    if not isinstance(tt, dict):
                        continue
                    np_id = str(tt.get("npCommunicationId") or "").strip()
                    if not np_id:
                        continue
                    svc = str(tt.get("npServiceName") or "").strip() or "trophy2"
                    plat = str(tt.get("trophyTitlePlatform") or "").strip() or (
                        "PS5" if svc == "trophy2" else "PS4"
                    )
                    return np_id, svc, plat
        return None

    # 1. User's own PSN account
    hit = _probe_account("me", chunks_full)
    if hit is not None:
        return hit

    # 2. Optional user-configured public lookup handles (local config only, never hardcoded)
    handles = list(dict.fromkeys([*load_psn_lookup_handles(data_dir), *extra_handles]))
    seen_accounts: set[str] = {"me"}
    for h in handles:
        aid = resolve_psn_online_id(access_token, h, transport=http)
        if aid and aid not in seen_accounts:
            seen_accounts.add(aid)
            hit = _probe_account(aid, chunks_full)
            if hit is not None:
                return hit

    # 3. User's PSN friends list (probed in parallel with top chunk so unmatched PC games finish fast)
    friend_ids = [
        fid
        for fid in fetch_psn_friend_account_ids(access_token, limit=15, transport=http)
        if fid not in seen_accounts
    ]
    if friend_ids:
        if transport is None and len(friend_ids) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(friend_ids))) as pool:
                for res in pool.map(lambda fid: _probe_account(fid, chunks_fast), friend_ids):
                    if res is not None:
                        return res
        else:
            for fid in friend_ids:
                hit = _probe_account(fid, chunks_fast)
                if hit is not None:
                    return hit

    return None


def auto_sync_psn_catalog_for_game(
    conn: sqlite3.Connection,
    *,
    game_id: int,
    game_name: str,
    npsso: str,
    data_dir: Path,
    np_communication_id: str | None = None,
    np_service_name: str | None = None,
    psn_platform: str | None = None,
    transport: PsnTransport | None = None,
    clock: Clock = utc_now,
) -> tuple[str | None, str | None, int]:
    """Sync a game's PSN trophy list & earned unlocks — reusing linked ``NPWR`` or auto-resolving."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)

    resolved_np = np_communication_id.strip() if np_communication_id and np_communication_id.strip() else None
    resolved_svc = np_service_name
    resolved_plat = psn_platform

    # Step 0: Reuse an already-linked PSN NPWR ID on this game if present!
    if resolved_np is None:
        existing_link = conn.execute(
            "SELECT external_id, extra FROM game_external_ids WHERE game_id = ? AND platform = 'psn' LIMIT 1",
            (game_id,),
        ).fetchone()
        if existing_link is not None and existing_link["external_id"]:
            resolved_np = str(existing_link["external_id"]).strip()
            try:
                ex = json.loads(existing_link["extra"] or "{}")
                if isinstance(ex, dict):
                    if not resolved_svc and ex.get("np_service_name"):
                        resolved_svc = str(ex["np_service_name"]).strip()
                    if not resolved_plat and ex.get("psn_platform"):
                        resolved_plat = str(ex["psn_platform"]).strip()
            except json.JSONDecodeError:
                pass

    # Step 1: If still unlinked, check auto-match opt-out, then user's own PSN list, then global Store+friends
    if resolved_np is None:
        flag_row = conn.execute(
            "SELECT disable_auto_match FROM games WHERE id = ?", (game_id,)
        ).fetchone()
        if flag_row is not None and int(flag_row["disable_auto_match"] or 0) == 1:
            return None, None, 0
        want_norm = _norm_psn_title(game_name)
        if want_norm:
            try:
                for pt in fetch_psn_titles(token, transport=http):
                    if _norm_psn_title(pt.name) == want_norm:
                        resolved_np = pt.np_communication_id
                        resolved_svc = pt.np_service_name
                        resolved_plat = pt.platform
                        break
            except AdapterError:
                pass
    if resolved_np is None:
        hit = resolve_np_communication_id_for_title(
            token, game_name, data_dir=data_dir, transport=http
        )
        if hit is None:
            return None, None, 0
        resolved_np, resolved_svc, resolved_plat = hit

    np_id = normalize_np_communication_id(resolved_np)
    plat_label = (resolved_plat or ("PS5" if (resolved_svc or "trophy2") == "trophy2" else "PS4")).strip()
    final_svc = resolved_svc or ("trophy2" if "PS5" in plat_label.upper() else "trophy")

    # Try fetching user's own earned trophies first (updates unlocks!), falling back to global catalog-only
    items: list[ImportedAchievement] | None = None
    for try_svc in dict.fromkeys([final_svc, "trophy" if final_svc == "trophy2" else "trophy2"]):
        try:
            items = fetch_psn_trophies_for_title(
                token,
                PsnTitle(
                    np_communication_id=np_id,
                    name=game_name,
                    platform=plat_label,
                    np_service_name=try_svc,
                ),
                transport=http,
            )
            final_svc = try_svc
            break
        except AdapterError:
            items = None

    if items is None:
        final_svc, items = fetch_psn_trophy_catalog_only(
            token,
            np_id,
            np_service_name=resolved_svc,
            psn_platform=resolved_plat,
            transport=http,
        )
    plat_label = (resolved_plat or ("PS5" if final_svc == "trophy2" else "PS4")).strip()
    with transaction(conn):
        set_external_id(
            conn,
            game_id,
            "psn",
            np_id,
            extra={"psn_platform": plat_label, "np_service_name": final_svc},
            clock=clock,
        )
        res = record_imported_achievements(
            conn,
            game_id=game_id,
            items=items,
            source="platform_import",
            origin="platform_import",
            verification_level="platform_verified",
            adapter_id="psn",
            clock=clock,
        )
    return np_id, final_svc, res.definitions_seen


@dataclass(frozen=True)
class PsnCatalogMatchSummary:
    checked: int
    matched: int
    definitions_imported: int
    unmatched: int


def auto_match_psn_catalogs(
    conn: sqlite3.Connection,
    *,
    npsso: str,
    data_dir: Path,
    game_ids: Sequence[int] | None = None,
    played_only: bool = False,
    limit: int | None = None,
    transport: PsnTransport | None = None,
    clock: Clock = utc_now,
) -> PsnCatalogMatchSummary:
    """Bulk auto-match real games lacking PSN trophies via Sony Store + account/handles/friends.

    Reuses a single OAuth token, resolved lookup handles, and friends list across the batch.
    """
    from ..registry import list_games

    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)

    have_psn = {
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT game_id FROM achievements "
            "WHERE game_id IS NOT NULL AND source = 'platform_import' "
            "AND lower(coalesce(platform, '')) = 'psn'"
        )
    }
    real_game_ids = {
        int(r[0])
        for r in conn.execute("SELECT id FROM games WHERE category = 'game' AND disable_auto_match = 0")
    }
    played_ids: set[int] | None = None
    if played_only:
        played_ids = {
            int(r[0])
            for r in conn.execute(
                """
                SELECT DISTINCT game_id FROM sessions WHERE game_id IS NOT NULL
                UNION
                SELECT DISTINCT a.game_id FROM achievements a
                JOIN achievement_unlocks u ON u.achievement_id = a.id
                WHERE a.game_id IS NOT NULL
                """
            )
        }

    all_games = {g.id: g for g in list_games(conn)}
    if game_ids is not None:
        targets = [all_games[gid] for gid in dict.fromkeys(game_ids) if gid in all_games and gid in real_game_ids]
    else:
        targets = [
            g
            for g in all_games.values()
            if g.id in real_game_ids
            and g.id not in have_psn
            and (played_ids is None or g.id in played_ids)
        ]
    if limit is not None:
        targets = targets[: max(0, limit)]
    if not targets:
        return PsnCatalogMatchSummary(checked=0, matched=0, definitions_imported=0, unmatched=0)

    # Pre-resolve lookup account IDs ONCE for the whole batch (cap friends to 10 for fast response)
    my_titles_by_norm: dict[str, tuple[str, str, str]] = {}
    try:
        for pt in fetch_psn_titles(token, transport=http):
            nk = _norm_psn_title(pt.name)
            if nk and nk not in my_titles_by_norm:
                my_titles_by_norm[nk] = (pt.np_communication_id, pt.np_service_name, pt.platform)
    except AdapterError:
        pass

    probe_accounts: list[str] = ["me"]
    seen_accts: set[str] = {"me"}
    for h in load_psn_lookup_handles(data_dir):
        aid = resolve_psn_online_id(token, h, transport=http)
        if aid and aid not in seen_accts:
            seen_accts.add(aid)
            probe_accounts.append(aid)
    for fid in fetch_psn_friend_account_ids(token, limit=10, transport=http):
        if fid not in seen_accts:
            seen_accts.add(fid)
            probe_accounts.append(fid)

    hdrs = {"Authorization": f"Bearer {token}", "Accept-Language": "en-US"}

    def _probe_one(acct: str, ch: list[str]) -> tuple[str, str, str] | None:
        url = (
            f"{_TROPHY_BASE}/users/{acct}/titles/trophyTitles?"
            + urlencode({"npTitleIds": ",".join(ch)})
        )
        try:
            resp = http.request("GET", url, headers=hdrs)
        except AdapterError:
            return None
        if resp.status != 200:
            return None
        try:
            data = _json_obj(resp)
        except AdapterError:
            return None
        for t in data.get("titles") or []:
            if not isinstance(t, dict):
                continue
            for tt in t.get("trophyTitles") or []:
                if not isinstance(tt, dict):
                    continue
                np_id = str(tt.get("npCommunicationId") or "").strip()
                if not np_id:
                    continue
                svc = str(tt.get("npServiceName") or "").strip() or "trophy2"
                plat = str(tt.get("trophyTitlePlatform") or "").strip() or (
                    "PS5" if svc == "trophy2" else "PS4"
                )
                return (np_id, svc, plat)
        return None

    def _match_game(g):
        nk = _norm_psn_title(g.name)
        hit = my_titles_by_norm.get(nk) if nk else None
        if hit is None:
            tids = search_psn_store_title_ids(token, g.name, transport=http)
            if not tids:
                return g, None, None
            top_chunk = tids[:5]
            if transport is None and len(probe_accounts) > 1:
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(probe_accounts))) as pool:
                    for res in pool.map(lambda acct: _probe_one(acct, top_chunk), probe_accounts):
                        if res is not None:
                            hit = res
                            break
            else:
                for acct in probe_accounts:
                    hit = _probe_one(acct, top_chunk)
                    if hit is not None:
                        break
        if hit is None:
            return g, None, None
        np_id, svc, plat = hit
        try:
            final_svc, items = fetch_psn_trophy_catalog_only(
                token, np_id, np_service_name=svc, psn_platform=plat, transport=http
            )
            return g, (np_id, final_svc, plat), items
        except (AdapterError, ValueError):
            return g, None, None

    checked = matched = total_defs = unmatched = 0
    for g in targets:
        checked += 1
        _g, meta, items = _match_game(g)
        if meta is None or not items:
            unmatched += 1
            continue
        np_id, final_svc, plat = meta
        with transaction(conn):
            set_external_id(
                conn,
                g.id,
                "psn",
                normalize_np_communication_id(np_id),
                extra={"psn_platform": plat, "np_service_name": final_svc},
                clock=clock,
            )
            res = record_imported_achievements(
                conn,
                game_id=g.id,
                items=items,
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="psn",
                clock=clock,
            )
        matched += 1
        total_defs += res.definitions_seen

    return PsnCatalogMatchSummary(
        checked=checked,
        matched=matched,
        definitions_imported=total_defs,
        unmatched=unmatched,
    )


def refresh_psn_game_icon_urls(
    conn: sqlite3.Connection,
    *,
    npsso: str,
    data_dir: Path,
    transport: PsnTransport | None = None,
) -> int:
    """Populate missing ``games.icon_url`` from Sony's official ``trophyTitleIconUrl``."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    token = exchange_npsso_for_access_token(npsso, transport=transport)
    titles = fetch_psn_titles(token, transport=transport)
    updated = 0
    with transaction(conn):
        for title in titles:
            if not title.icon_url:
                continue
            target = find_game_by_external_id(conn, "psn", title.np_communication_id) or find_game_loose(
                conn, title.name
            )
            if target is None:
                continue
            cur = conn.execute(
                "UPDATE games SET icon_url = ? WHERE id = ? AND (icon_url IS NULL OR trim(icon_url) = '')",
                (title.icon_url, target.id),
            )
            updated += cur.rowcount
    return updated


def sync_psn_rarity_for_database(
    conn: sqlite3.Connection,
    *,
    npsso: str,
    data_dir: Path,
    game_id: int | None = None,
    limit: int | None = None,
    only_missing: bool = False,
    transport: PsnTransport | None = None,
    max_workers: int = 6,
) -> tuple[int, int]:
    """Backfill official Sony ``trophyEarnedRate`` into ``achievements.rarity_percent``."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    missing_gids: set[int] | None = None
    if only_missing:
        missing_gids = {
            int(r[0])
            for r in conn.execute(
                """
                SELECT DISTINCT game_id FROM achievements
                WHERE game_id IS NOT NULL
                  AND source = 'platform_import'
                  AND lower(coalesce(platform, '')) = 'psn'
                  AND rarity_percent IS NULL
                """
            )
        }
        if not missing_gids:
            return 0, 0
    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)
    titles = fetch_psn_titles(token, transport=http)

    work: list[tuple[int, PsnTitle]] = []
    for title in titles:
        target = find_game_by_external_id(conn, "psn", title.np_communication_id) or find_game_loose(
            conn, title.name
        )
        if target is None:
            continue
        if game_id is not None and target.id != game_id:
            continue
        if missing_gids is not None and target.id not in missing_gids:
            continue
        work.append((target.id, title))
    if limit is not None:
        work = work[: max(0, limit)]
    if not work:
        return 0, 0

    hdrs = {"Authorization": f"Bearer {token}", "Accept-Language": "en-US"}

    def _fetch_rates(item: tuple[int, PsnTitle]) -> tuple[int, str, list[tuple[float, int, str]]]:
        gid, title = item
        url = (
            f"{_TROPHY_BASE}/users/me/npCommunicationIds/{title.np_communication_id}"
            f"/trophyGroups/all/trophies?{urlencode({'npServiceName': title.np_service_name})}"
        )
        try:
            resp = http.request("GET", url, headers=hdrs)
        except AdapterError:
            return gid, title.np_communication_id, []
        if resp.status != 200:
            return gid, title.np_communication_id, []
        try:
            data = _json_obj(resp)
        except AdapterError:
            return gid, title.np_communication_id, []
        updates: list[tuple[float, int, str]] = []
        for entry in data.get("trophies") or []:
            if not isinstance(entry, dict) or entry.get("trophyId") is None:
                continue
            raw_rate = entry.get("trophyEarnedRate")
            if raw_rate is None or isinstance(raw_rate, bool):
                continue
            try:
                pct = round(float(raw_rate), 2)
            except (TypeError, ValueError):
                continue
            if 0.0 <= pct <= 100.0:
                key = f"psn_{title.np_communication_id}_{entry['trophyId']}"
                updates.append((pct, gid, key))
        return gid, title.np_communication_id, updates

    use_pool = transport is None and len(work) > 1 and max_workers > 1
    results: list[tuple[int, str, list[tuple[float, int, str]]]] = []
    if use_pool:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(work))) as pool:
            results = list(pool.map(_fetch_rates, work))
    else:
        results = [_fetch_rates(item) for item in work]

    games_updated: set[int] = set()
    rows_updated = 0
    with transaction(conn):
        for gid, _np_id, updates in results:
            if not updates:
                continue
            changed_here = 0
            for pct, g_id, key in updates:
                cur = conn.execute(
                    """
                    UPDATE achievements
                    SET rarity_percent = ?
                    WHERE game_id = ? AND source = 'platform_import'
                      AND lower(coalesce(platform, '')) = 'psn' AND key = ?
                    """,
                    (pct, g_id, key),
                )
                changed_here += cur.rowcount
            if changed_here > 0:
                games_updated.add(gid)
                rows_updated += changed_here
    return len(games_updated), rows_updated


def sync_psn_hidden_and_descriptions(
    conn: sqlite3.Connection,
    *,
    npsso: str,
    data_dir: Path,
    game_id: int | None = None,
    only_missing: bool = False,
    transport: PsnTransport | None = None,
    max_workers: int = 6,
) -> tuple[int, int]:
    """Backfill official Sony ``trophyHidden`` flags and missing descriptions for PSN games."""
    from ..registry import list_external_ids

    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    links = [e for e in list_external_ids(conn, game_id=game_id) if e.platform == "psn"]
    if only_missing and links:
        missing_gids = {
            int(r[0])
            for r in conn.execute(
                """
                SELECT DISTINCT game_id FROM achievements
                WHERE game_id IS NOT NULL
                  AND source = 'platform_import'
                  AND lower(coalesce(platform, '')) = 'psn'
                  AND (description IS NULL OR trim(description) = '')
                """
            )
        }
        links = [e for e in links if e.game_id in missing_gids]
    if not links:
        return 0, 0
    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)

    def _fetch_one(link):
        svc = None
        if isinstance(link.extra, dict) and link.extra.get("np_service_name"):
            svc = str(link.extra["np_service_name"])
        try:
            _resolved_svc, items = fetch_psn_trophy_catalog_only(
                token, link.external_id, np_service_name=svc, transport=http
            )
            return link.game_id, items
        except (AdapterError, ValueError):
            if svc is not None:
                try:
                    _resolved_svc, items = fetch_psn_trophy_catalog_only(
                        token, link.external_id, np_service_name=None, transport=http
                    )
                    return link.game_id, items
                except (AdapterError, ValueError):
                    return link.game_id, []
            return link.game_id, []

    use_pool = transport is None and len(links) > 1 and max_workers > 1
    if use_pool:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(links))) as pool:
            results = list(pool.map(_fetch_one, links))
    else:
        results = [_fetch_one(link) for link in links]

    games_updated: set[int] = set()
    rows_updated = 0
    with transaction(conn):
        for gid, items in results:
            if not items:
                continue
            changed_here = 0
            for it in items:
                cur = conn.execute(
                    """
                    UPDATE achievements
                    SET is_hidden = CASE WHEN ? = 1 THEN 1 ELSE is_hidden END,
                        description = CASE
                            WHEN (description IS NULL OR trim(description) = '') AND ? IS NOT NULL THEN ?
                            ELSE description
                        END
                    WHERE game_id = ? AND source = 'platform_import'
                      AND lower(coalesce(platform, '')) = 'psn' AND key = ?
                      AND (
                            (? = 1 AND is_hidden = 0)
                         OR ((description IS NULL OR trim(description) = '') AND ? IS NOT NULL)
                      )
                    """,
                    (
                        int(it.is_hidden),
                        it.description,
                        it.description,
                        gid,
                        it.key,
                        int(it.is_hidden),
                        it.description,
                    ),
                )
                changed_here += cur.rowcount
            if changed_here > 0:
                games_updated.add(gid)
                rows_updated += changed_here
    return len(games_updated), rows_updated


# -- Database sync (unifies cross-progression + console-only games) -----------


def _resolve_or_create_psn_game(
    conn: sqlite3.Connection, title: PsnTitle, *, clock: Clock
) -> tuple[int, bool]:
    """Return ``(game_id, created_new)``, linking existing PC games by name."""
    def _save_icon_url(game_id: int) -> None:
        if title.icon_url:
            conn.execute(
                "UPDATE games SET icon_url = coalesce(icon_url, ?) WHERE id = ?",
                (title.icon_url, game_id),
            )

    by_ext = find_game_by_external_id(conn, "psn", title.np_communication_id)
    if by_ext is not None:
        _save_icon_url(by_ext.id)
        return by_ext.id, False

    by_name = find_game_loose(conn, title.name)
    if by_name is not None:
        set_external_id(
            conn,
            by_name.id,
            "psn",
            title.np_communication_id,
            extra={"psn_platform": title.platform, "np_service_name": title.np_service_name},
            clock=clock,
        )
        _save_icon_url(by_name.id)
        return by_name.id, False

    gid = add_game(conn, title.name, clock=clock)
    set_external_id(
        conn,
        gid,
        "psn",
        title.np_communication_id,
        extra={"psn_platform": title.platform, "np_service_name": title.np_service_name},
        clock=clock,
    )
    _save_icon_url(gid)
    return gid, True


def sync_psn_account(
    conn: sqlite3.Connection,
    *,
    npsso: str,
    data_dir: Path,
    title_filter: str = "",
    transport: PsnTransport | None = None,
    clock: Clock = utc_now,
    max_workers: int = 6,
) -> PsnSyncSummary:
    """Sync all (or filtered) PSN trophy titles and trophies into SQLite."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)
    titles = fetch_psn_titles(token, transport=http)
    needle = title_filter.strip().casefold()
    if needle:
        titles = [t for t in titles if needle in t.name.casefold()]

    def _fetch_title(title: PsnTitle) -> tuple[PsnTitle, list[ImportedAchievement] | None]:
        try:
            return title, fetch_psn_trophies_for_title(token, title, transport=http)
        except AdapterError:
            if len(titles) == 1:
                raise
            return title, None

    if transport is None and len(titles) > 1 and max_workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(titles))) as pool:
            fetched = list(pool.map(_fetch_title, titles))
    else:
        fetched = [_fetch_title(title) for title in titles]

    created = 0
    linked = 0
    seen = 0
    newly = 0
    already = 0
    synced = 0
    for title, items in fetched:
        if items is None:
            continue
        with transaction(conn):
            gid, was_new = _resolve_or_create_psn_game(conn, title, clock=clock)
            res = record_imported_achievements(
                conn,
                game_id=gid,
                items=items,
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="psn",
                clock=clock,
            )
        synced += 1
        if was_new:
            created += 1
        else:
            linked += 1
        seen += res.definitions_seen
        newly += res.newly_unlocked
        already += res.already_unlocked

    return PsnSyncSummary(
        games_synced=synced,
        games_created=created,
        games_linked_existing=linked,
        trophies_seen=seen,
        newly_unlocked=newly,
        already_unlocked=already,
    )


def sync_psn_recent_delta(
    conn: sqlite3.Connection,
    *,
    npsso: str,
    data_dir: Path,
    recent_limit: int = 10,
    transport: PsnTransport | None = None,
    clock: Clock = utc_now,
) -> PsnSyncSummary:
    """Fast background delta sync: checks the user's most recent PSN titles in 1 API call.

    Only fetches full trophy lists for titles whose Sony ``earnedTrophies`` count exceeds
    what is already unlocked in SQLite (or titles not yet registered). Ideal for periodic
    background polling with minimal API traffic.
    """
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)
    url = f"{_TROPHY_BASE}/users/me/trophyTitles?{urlencode({'limit': max(1, min(recent_limit, 25)), 'offset': 0})}"
    resp = http.request("GET", url, headers={"Authorization": f"Bearer {token}"})
    if resp.status in (401, 403):
        raise AdapterError(f"PSN rejected access token (HTTP {resp.status})")
    if resp.status != 200:
        raise AdapterError(f"PSN trophyTitles failed (HTTP {resp.status})")
    data = _json_obj(resp)

    changed_titles: list[PsnTitle] = []
    for entry in data.get("trophyTitles") or []:
        if not isinstance(entry, dict):
            continue
        np_id = str(entry.get("npCommunicationId") or "").strip()
        name = str(entry.get("trophyTitleName") or "").strip()
        if not np_id or not name:
            continue
        earned = entry.get("earnedTrophies") or {}
        sony_earned = sum(
            int(earned.get(k) or 0) for k in ("bronze", "silver", "gold", "platinum")
        )
        existing_game = find_game_by_external_id(conn, "psn", np_id)
        needs_fetch = existing_game is None
        if existing_game is not None:
            local_earned = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM achievement_unlocks u
                    JOIN achievements a ON a.id = u.achievement_id
                    WHERE a.game_id = ? AND a.key LIKE ?
                    """,
                    (existing_game.id, f"psn_{np_id}_%"),
                ).fetchone()[0]
            )
            if sony_earned > local_earned:
                needs_fetch = True
        if needs_fetch:
            plat = str(entry.get("trophyTitlePlatform") or "PS").strip()
            service = str(entry.get("npServiceName") or ("trophy2" if "PS5" in plat.upper() else "trophy"))
            icon = entry.get("trophyTitleIconUrl")
            changed_titles.append(
                PsnTitle(
                    np_communication_id=np_id,
                    name=name,
                    platform=plat,
                    np_service_name=service,
                    icon_url=str(icon).strip() if isinstance(icon, str) and icon.strip() else None,
                )
            )

    created = linked = seen = newly = already = synced = 0
    for title in changed_titles:
        try:
            items = fetch_psn_trophies_for_title(token, title, transport=http)
        except AdapterError:
            continue
        with transaction(conn):
            gid, was_new = _resolve_or_create_psn_game(conn, title, clock=clock)
            res = record_imported_achievements(
                conn,
                game_id=gid,
                items=items,
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="psn",
                clock=clock,
            )
        synced += 1
        if was_new:
            created += 1
        else:
            linked += 1
        seen += res.definitions_seen
        newly += res.newly_unlocked
        already += res.already_unlocked

    return PsnSyncSummary(
        games_synced=synced,
        games_created=created,
        games_linked_existing=linked,
        trophies_seen=seen,
        newly_unlocked=newly,
        already_unlocked=already,
    )


# -- Zero-auth offline JSON import --------------------------------------------


def import_psn_json_file(
    conn: sqlite3.Connection,
    path: str | Path,
    *,
    clock: Clock = utc_now,
) -> PsnSyncSummary:
    """Import PSN titles & trophies from a local JSON file (zero Sony auth/network).

    Expected format::

        {
          "games": [
            {
              "title": "Zenless Zone Zero",
              "np_communication_id": "NPWR32100_00",
              "platform": "PS5",
              "trophies": [
                {
                  "id": "0",
                  "title": "Welcome to New Eridu",
                  "description": "Complete the prologue.",
                  "grade": "bronze",
                  "earned": true,
                  "earned_at": "2026-01-05T14:00:00.000Z",
                  "icon_url": "https://image.api.playstation.com/..."
                }
              ]
            }
          ]
        }
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdapterError(f"could not read PSN JSON file: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("games"), list):
        raise AdapterError("PSN JSON file must be an object containing a 'games' list")

    created = linked = seen = newly = already = 0
    for idx, g in enumerate(data["games"]):
        if not isinstance(g, dict):
            raise AdapterError(f"games[{idx}] must be an object")
        name = str(g.get("title") or "").strip()
        np_id = str(g.get("np_communication_id") or f"file_{idx}").strip()
        plat = str(g.get("platform") or "PS5").strip()
        if not name:
            raise AdapterError(f"games[{idx}].title must be non-empty")
        raw_trophies = g.get("trophies")
        if not isinstance(raw_trophies, list):
            raise AdapterError(f"games[{idx}].trophies must be a list")

        title = PsnTitle(
            np_communication_id=np_id,
            name=name,
            platform=plat,
            np_service_name="trophy2" if "PS5" in plat.upper() else "trophy",
        )
        items: list[ImportedAchievement] = []
        for t_idx, t in enumerate(raw_trophies):
            if not isinstance(t, dict):
                raise AdapterError(f"games[{idx}].trophies[{t_idx}] must be an object")
            tid = str(t.get("id") if t.get("id") is not None else t_idx).strip()
            t_title = str(t.get("title") or "").strip()
            if not t_title:
                raise AdapterError(f"games[{idx}].trophies[{t_idx}].title must be non-empty")
            raw_desc = t.get("description")
            desc = str(raw_desc).strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
            earned = bool(t.get("earned"))
            earned_at = _parse_psn_iso(t.get("earned_at")) if earned else None
            icon = t.get("icon_url")
            items.append(
                ImportedAchievement(
                    key=f"psn_{np_id}_{tid}",
                    title=t_title,
                    description=desc,
                    achieved=earned,
                    unlocked_at=earned_at,
                    payload={"psn_np_communication_id": np_id, "psn_trophy_id": tid, "psn_platform": plat},
                    platform="psn",
                    grade=_clean_grade(t.get("grade")),
                    icon_url=str(icon).strip() if isinstance(icon, str) and icon.strip() else None,
                )
            )

        with transaction(conn):
            gid, was_new = _resolve_or_create_psn_game(conn, title, clock=clock)
            res = record_imported_achievements(
                conn,
                game_id=gid,
                items=items,
                source="platform_import",
                origin="platform_import",
                verification_level="platform_verified",
                adapter_id="psn",
                clock=clock,
            )
        if was_new:
            created += 1
        else:
            linked += 1
        seen += res.definitions_seen
        newly += res.newly_unlocked
        already += res.already_unlocked

    return PsnSyncSummary(
        games_synced=len(data["games"]),
        games_created=created,
        games_linked_existing=linked,
        trophies_seen=seen,
        newly_unlocked=newly,
        already_unlocked=already,
    )


def sync_psn_trophy_groups_for_database(
    conn: sqlite3.Connection,
    *,
    npsso: str,
    data_dir: Path,
    game_id: int | None = None,
    only_missing: bool = False,
    transport: PsnTransport | None = None,
    max_workers: int = 6,
) -> tuple[int, int]:
    """Backfill official PSN trophy groups (Base Game vs DLC/Chapters) for PSN-linked games.

    Returns ``(games_updated, rows_updated)``.
    """
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    sql = """
        SELECT DISTINCT e.game_id, e.external_id, e.extra
        FROM game_external_ids e
        JOIN achievements a ON a.game_id = e.game_id AND lower(coalesce(a.platform, '')) = 'psn'
        WHERE e.platform = 'psn'
    """
    params: tuple = ()
    if only_missing:
        sql += " AND a.group_id IS NULL"
    if game_id is not None:
        sql += " AND e.game_id = ?"
        params = (game_id,)
    links = conn.execute(sql, params).fetchall()

    # Also pick up any additional NPWR IDs present in achievements.key (e.g. merged PS4+PS5 games)
    targets: dict[tuple[int, str], str] = {}
    for link in links:
        gid = int(link["game_id"])
        np_id = str(link["external_id"] or "").strip()
        if not np_id:
            continue
        svc_hint = "trophy2"
        if link["extra"]:
            try:
                ex = json.loads(link["extra"])
                if isinstance(ex, dict) and ex.get("np_service_name"):
                    svc_hint = str(ex["np_service_name"]).strip()
            except json.JSONDecodeError:
                pass
        targets[(gid, np_id)] = svc_hint

    key_sql = (
        "SELECT DISTINCT game_id, key FROM achievements "
        "WHERE game_id IS NOT NULL AND lower(coalesce(platform, '')) = 'psn' AND key LIKE 'psn_%'"
    )
    if only_missing:
        key_sql += " AND group_id IS NULL"
    key_params: tuple = ()
    if game_id is not None:
        key_sql += " AND game_id = ?"
        key_params = (game_id,)
    for r in conn.execute(key_sql, key_params).fetchall():
        gid = int(r["game_id"])
        parts = str(r["key"]).split("_")
        # psn_NPWR12345_00_<tid>
        if len(parts) >= 4 and parts[0] == "psn" and parts[1].startswith("NPWR"):
            np_id = f"{parts[1]}_{parts[2]}"
            targets.setdefault((gid, np_id), "trophy2")

    if not targets:
        return (0, 0)

    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)
    hdrs = {"Authorization": f"Bearer {token}", "Accept-Language": "en-US"}

    def _fetch_groups(item: tuple[tuple[int, str], str]) -> tuple[int, list[tuple[str, str, int, int, str]]]:
        (gid, np_id), svc_hint = item
        svcs = [svc_hint, "trophy" if svc_hint == "trophy2" else "trophy2"]
        def_doc: dict[str, Any] | None = None
        resolved_svc = svc_hint
        for svc in svcs:
            url = (
                f"{_TROPHY_BASE}/npCommunicationIds/{np_id}"
                f"/trophyGroups/all/trophies?{urlencode({'npServiceName': svc})}"
            )
            try:
                resp = http.request("GET", url, headers=hdrs)
            except AdapterError:
                continue
            if resp.status == 200:
                resolved_svc = svc
                try:
                    def_doc = _json_obj(resp)
                except AdapterError:
                    def_doc = None
                break
        if def_doc is None:
            return gid, []
        group_names = fetch_psn_trophy_groups(
            token, np_id, np_service_name=resolved_svc, transport=http
        )
        updates: list[tuple[str, str, int, int, str]] = []
        for entry in def_doc.get("trophies") or []:
            if not isinstance(entry, dict) or entry.get("trophyId") is None:
                continue
            tid = str(entry["trophyId"])
            grp_id, grp_name, is_dlc = _group_meta_for_trophy(entry, group_names)
            if grp_id is None:
                continue
            key = f"psn_{np_id}_{tid}"
            updates.append((grp_id, grp_name or "Base Game", 1 if is_dlc else 0, gid, key))
        return gid, updates

    target_items = list(targets.items())
    if transport is None and len(target_items) > 1 and max_workers > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(target_items))) as pool:
            fetched = list(pool.map(_fetch_groups, target_items))
    else:
        fetched = [_fetch_groups(it) for it in target_items]

    updated_game_ids: set[int] = set()
    rows_updated = 0
    for gid, updates in fetched:
        if updates:
            with transaction(conn):
                cur = conn.executemany(
                    """
                    UPDATE achievements
                    SET group_id = ?, group_name = ?, is_dlc = ?
                    WHERE game_id = ? AND key = ?
                    """,
                    updates,
                )
                if cur.rowcount > 0:
                    updated_game_ids.add(gid)
                    rows_updated += cur.rowcount
    return (len(updated_game_ids), rows_updated)


@dataclass(frozen=True)
class PsnLivePresence:
    online: bool
    platform: str | None        # e.g. "PS5", "PS4", "PS3", "PS Vita"
    title_name: str | None      # e.g. "Grand Theft Auto VI"
    np_title_id: str | None = None
    game_status: str | None = None


_PSN_PRESENCE_PLATFORM_MAP = {
    "ps5": "PS5",
    "ps4": "PS4",
    "ps3": "PS3",
    "psvita": "PS Vita",
    "vita": "PS Vita",
    "psapp": "PS App",
}


def _normalize_psn_device(raw: str | None) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return "PlayStation"
    return _PSN_PRESENCE_PLATFORM_MAP.get(clean.lower(), clean.upper())


def fetch_psn_live_presence(
    *,
    npsso: str,
    access_token: str | None = None,
    transport: PsnTransport | None = None,
    data_dir: Path | None = None,
) -> tuple[PsnLivePresence, str]:
    """Read-only check of the user's current PlayStation online/playing status.

    Returns ``(presence, access_token)`` so long-running pollers can reuse the
    short-lived Bearer token (~50 min) without re-exchanging ``npsso`` on every
    poll. Automatically refreshes the Bearer token once on HTTP 401.
    """
    if data_dir is not None:
        require_plugin_enabled(
            BUILTIN_MANIFESTS["psn"], data_dir=data_dir, required_permission="network:psn"
        )
    http = transport or UrllibPsnTransport()
    token = access_token or exchange_npsso_for_access_token(npsso, transport=http)
    hdrs = {"Authorization": f"Bearer {token}", "Accept-Language": "en-US"}
    resp = http.request("GET", _BASIC_PRESENCE_URL, headers=hdrs, timeout=10.0)
    if resp.status == 401 and access_token is not None:
        token = exchange_npsso_for_access_token(npsso, transport=http)
        hdrs = {"Authorization": f"Bearer {token}", "Accept-Language": "en-US"}
        resp = http.request("GET", _BASIC_PRESENCE_URL, headers=hdrs, timeout=10.0)
    if resp.status != 200:
        raise AdapterError(f"PSN presence request failed (HTTP {resp.status})")
    doc = _json_obj(resp)
    bp = doc.get("basicPresence") if isinstance(doc.get("basicPresence"), dict) else doc
    ppi = bp.get("primaryPlatformInfo") if isinstance(bp.get("primaryPlatformInfo"), dict) else {}
    online_status = str(ppi.get("onlineStatus") or "").strip().lower()
    avail = str(bp.get("availability") or "").strip().lower()
    is_online = online_status == "online" or avail == "availabletoplay"
    base_plat = _normalize_psn_device(ppi.get("platform")) if ppi.get("platform") else None

    games_info = bp.get("gameTitleInfoList")
    if is_online and isinstance(games_info, list) and games_info:
        first = games_info[0] if isinstance(games_info[0], dict) else {}
        tname = str(first.get("titleName") or "").strip()
        if tname:
            fmt = first.get("format") or ppi.get("platform")
            np_tid = str(first.get("npTitleId") or "").strip() or None
            gstatus = str(first.get("gameStatus") or "").strip() or None
            return (
                PsnLivePresence(
                    online=True,
                    platform=_normalize_psn_device(fmt),
                    title_name=tname,
                    np_title_id=np_tid,
                    game_status=gstatus,
                ),
                token,
            )
    return (
        PsnLivePresence(
            online=is_online,
            platform=base_plat,
            title_name=None,
        ),
        token,
    )
