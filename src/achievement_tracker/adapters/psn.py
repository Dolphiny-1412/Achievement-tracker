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
import gzip
import json
import re
import sqlite3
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
    transport: PsnTransport | None = None,
    max_workers: int = 6,
) -> tuple[int, int]:
    """Backfill official Sony ``trophyEarnedRate`` into ``achievements.rarity_percent``."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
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
    http = transport or UrllibPsnTransport()
    token = exchange_npsso_for_access_token(npsso, transport=http)
    links = [e for e in list_external_ids(conn, game_id=game_id) if e.platform == "psn"]
    if not links:
        return 0, 0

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
) -> PsnSyncSummary:
    """Sync all (or filtered) PSN trophy titles and trophies into SQLite."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["psn"],
        data_dir=data_dir,
        required_permission="network:psn",
    )
    token = exchange_npsso_for_access_token(npsso, transport=transport)
    titles = fetch_psn_titles(token, transport=transport)
    needle = title_filter.strip().casefold()
    if needle:
        titles = [t for t in titles if needle in t.name.casefold()]

    created = 0
    linked = 0
    seen = 0
    newly = 0
    already = 0
    for title in titles:
        items = fetch_psn_trophies_for_title(token, title, transport=transport)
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
        games_synced=len(titles),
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
