"""Optional read-only VALORANT PC match-stats adapter (HenrikDev API).

100% Vanguard-safe: uses only standard HTTPS GET requests to
``https://api.henrikdev.xyz`` and never touches ``VALORANT.exe``, memory,
or local Riot processes.

Disabled by default behind the ``valorant`` built-in plugin manifest.
Requires a user-supplied free API key stored in Windows Credential Manager
(``valorant_api_key``) or ``VALORANT_API_KEY`` env var, plus the user's
Riot ID (``name``, ``tag``, ``region``) saved locally in
``<data_dir>/valorant_state.json``.
"""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol
from urllib.parse import quote, urlencode, urlsplit

from ..db import transaction
from ..dedup import normalize_achievement_title
from ..plugins import BUILTIN_MANIFESTS, require_plugin_enabled
from ..registry import add_game, find_game_loose
from ..timeutil import Clock, to_iso, utc_now
from ..unlocks import sync_derived_platinums
from . import AdapterError, HttpResponse

VALORANT_HOSTS = frozenset({"api.henrikdev.xyz"})
VALID_VALORANT_REGIONS = frozenset({"na", "eu", "ap", "kr", "latam", "br"})
_API_BASE = "https://api.henrikdev.xyz"
_STATE_FILENAME = "valorant_state.json"
_MAX_PROCESSED_IDS = 5000
_BOMB_TIMER_MS = 45_000
_CLUTCH_DEFUSE_MIN_MS = 44_000  # <= 1.0s left on the 45s spike timer

_STAT_KEYS = (
    "matches",
    "kills",
    "wins",
    "headshots",
    "damage",
    "ability_casts",
    "ultimate_casts",
    "aces",
    "flawless",
    "clutches",
    "thrifties",
    "clutch_defuses",
)


@dataclass(frozen=True)
class ValorantTrophyDef:
    key: str
    title: str
    description: str
    grade: str
    stat_key: str | None  # None when not trackable via match JSON (e.g. wallbangs)
    target: int


# Official VALORANT trophy milestones (15/16 trackable automatically via match stats)
VALORANT_TROPHIES: tuple[ValorantTrophyDef, ...] = (
    ValorantTrophyDef("val_1_kill", "Who's next?", "Get 1 Kill", "bronze", "kills", 1),
    ValorantTrophyDef("val_1_win", "And that's how it gets done!", "Win 1 Game", "bronze", "wins", 1),
    ValorantTrophyDef("val_300_hs", "Right between the eyes.", "Get 300 Headshots", "silver", "headshots", 300),
    ValorantTrophyDef("val_1000_hs", "They're super dead!", "Get 1000 Headshots", "gold", "headshots", 1000),
    ValorantTrophyDef("val_250k_dmg", "That's going to leave a scar.", "Deal 250000 Damage", "silver", "damage", 250_000),
    ValorantTrophyDef("val_500k_dmg", "Looks like I got a little carried away.", "Deal 500000 Damage", "gold", "damage", 500_000),
    ValorantTrophyDef("val_2000_ab", "Time for a field test.", "Use your Abilities 2000 times", "silver", "ability_casts", 2000),
    ValorantTrophyDef("val_4000_ab", "Take control.", "Use your Abilities 4000 times", "gold", "ability_casts", 4000),
    ValorantTrophyDef("val_125_ult", "Here comes the party!", "Use your Ultimate 125 times", "silver", "ultimate_casts", 125),
    ValorantTrophyDef("val_300_ult", "You want to play? Let's play", "Use your Ultimate 300 times", "gold", "ultimate_casts", 300),
    ValorantTrophyDef("val_ace", "Must I do everything?", "Get an Ace", "gold", "aces", 1),
    ValorantTrophyDef("val_flawless", "Five in, five out.", "Get a Flawless", "bronze", "flawless", 1),
    ValorantTrophyDef("val_clutch", "I'm built different.", "Earn a Clutch", "silver", "clutches", 1),
    ValorantTrophyDef("val_thrifty", "Next time we'll use wooden sticks!", "Get a Thrifty", "bronze", "thrifties", 1),
    ValorantTrophyDef("val_defuse_1s", "Beep beep beep, enough of that.", "Successfully defuse a Spike with less than a second remaining", "silver", "clutch_defuses", 1),
    ValorantTrophyDef("val_10_wallbang", "I know exactly where you are.", "Get 10 Wallbang Kills", "silver", None, 10),
)


class ValorantTransport(Protocol):
    def get(self, url: str, *, headers: Mapping[str, str], timeout: float = 20.0) -> HttpResponse: ...


class UrllibValorantTransport:
    """Stdlib HTTPS GET transport strictly allowlisted to ``api.henrikdev.xyz``."""

    def get(self, url: str, *, headers: Mapping[str, str], timeout: float = 20.0) -> HttpResponse:
        parts = urlsplit(url)
        if parts.scheme != "https" or (parts.hostname or "").lower() not in VALORANT_HOSTS:
            raise AdapterError(f"refusing request to disallowed VALORANT host: {parts.hostname!r}")
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "AchievementTracker/1.0", **dict(headers)},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return HttpResponse(status=int(resp.status), body=resp.read())
        except urllib.error.HTTPError as exc:
            body = exc.read() if exc.fp is not None else b""
            return HttpResponse(status=int(exc.code), body=body)
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            raise AdapterError(f"VALORANT API request failed: {exc}") from exc


@dataclass(frozen=True)
class ValorantMatchDelta:
    match_id: str
    played_at: datetime | None
    kills: int
    wins: int
    headshots: int
    damage: int
    ability_casts: int
    ultimate_casts: int
    aces: int
    flawless: int
    clutches: int
    thrifties: int
    clutch_defuses: int


@dataclass(frozen=True)
class ValorantSyncSummary:
    game_id: int
    matches_fetched: int
    new_matches_processed: int
    newly_unlocked: int
    already_unlocked: int
    unlocked_titles: tuple[str, ...]
    stats: dict[str, int]
    region: str
    riot_id: str


def _default_stats() -> dict[str, int]:
    return {k: 0 for k in _STAT_KEYS}


def load_valorant_state(data_dir: Path) -> dict[str, Any]:
    path = Path(data_dir) / _STATE_FILENAME
    base: dict[str, Any] = {
        "name": "",
        "tag": "",
        "region": "eu",
        "processed_match_ids": [],
        "stats": _default_stats(),
        "last_synced_at": None,
    }
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return base
    if not isinstance(raw, dict):
        return base
    base["name"] = str(raw.get("name") or "").strip()
    base["tag"] = str(raw.get("tag") or "").strip().lstrip("#")
    reg = str(raw.get("region") or "eu").strip().lower()
    base["region"] = reg if reg in VALID_VALORANT_REGIONS else "eu"
    raw_ids = raw.get("processed_match_ids")
    if isinstance(raw_ids, list):
        base["processed_match_ids"] = [str(x) for x in raw_ids if isinstance(x, str) and x.strip()][-_MAX_PROCESSED_IDS:]
    raw_stats = raw.get("stats")
    if isinstance(raw_stats, dict):
        for k in _STAT_KEYS:
            val = raw_stats.get(k, 0)
            base["stats"][k] = int(val) if isinstance(val, int) and val >= 0 else 0
    base["last_synced_at"] = raw.get("last_synced_at") if isinstance(raw.get("last_synced_at"), str) else None
    return base


def save_valorant_state(data_dir: Path, state: Mapping[str, Any]) -> None:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / _STATE_FILENAME
    tmp = target.with_name(f".{_STATE_FILENAME}.tmp-{os.getpid()}")
    payload = {
        "name": str(state.get("name") or "").strip(),
        "tag": str(state.get("tag") or "").strip().lstrip("#"),
        "region": str(state.get("region") or "eu").strip().lower(),
        "processed_match_ids": list(state.get("processed_match_ids") or [])[-_MAX_PROCESSED_IDS:],
        "stats": {k: int((state.get("stats") or {}).get(k, 0)) for k in _STAT_KEYS},
        "last_synced_at": state.get("last_synced_at"),
    }
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def _as_int(val: Any) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(val))
    return 0


def _parse_match_timestamp(meta: Mapping[str, Any]) -> datetime | None:
    gs = meta.get("game_start")
    if isinstance(gs, (int, float)) and gs > 0:
        secs = gs / 1000.0 if gs > 10_000_000_000 else float(gs)
        try:
            return datetime.fromtimestamp(secs, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    started_at = meta.get("started_at")
    if isinstance(started_at, str) and started_at.strip():
        try:
            dt = datetime.fromisoformat(started_at.strip().replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def parse_match_for_player(
    match: Mapping[str, Any], *, name: str, tag: str
) -> ValorantMatchDelta | None:
    """Extract one player's achievement-relevant counters & round feats from a HenrikDev match object."""
    if not isinstance(match, Mapping):
        return None
    meta = match.get("metadata")
    if not isinstance(meta, Mapping):
        return None
    match_id = str(meta.get("matchid") or meta.get("match_id") or "").strip()
    if not match_id:
        return None

    # Locate player list (v3 uses players.all_players, v4 uses players list directly)
    players_node = match.get("players")
    if isinstance(players_node, Mapping):
        all_players = players_node.get("all_players") or []
    elif isinstance(players_node, list):
        all_players = players_node
    else:
        all_players = []

    want_name = name.strip().casefold()
    want_tag = tag.strip().lstrip("#").casefold()
    me: Mapping[str, Any] | None = None
    for p in all_players:
        if not isinstance(p, Mapping):
            continue
        pname = str(p.get("name") or "").strip().casefold()
        ptag = str(p.get("tag") or "").strip().lstrip("#").casefold()
        if pname == want_name and ptag == want_tag:
            me = p
            break
    if me is None:
        return None

    my_puuid = str(me.get("puuid") or "").strip()
    my_team = str(me.get("team") or me.get("team_id") or "").strip().lower()
    stats = me.get("stats") if isinstance(me.get("stats"), Mapping) else {}
    kills = _as_int(stats.get("kills"))
    headshots = _as_int(stats.get("headshots"))

    # Damage dealt (top-level damage_made in v3, stats.damage.dealt in v4)
    damage = _as_int(me.get("damage_made"))
    if damage == 0 and isinstance(stats.get("damage"), Mapping):
        damage = _as_int(stats["damage"].get("dealt"))

    # Ability & ultimate casts
    ab = me.get("ability_casts") if isinstance(me.get("ability_casts"), Mapping) else {}
    c_cast = _as_int(ab.get("c_cast") if "c_cast" in ab else ab.get("grenade"))
    q_cast = _as_int(ab.get("q_cast") if "q_cast" in ab else ab.get("ability1"))
    e_cast = _as_int(ab.get("e_cast") if "e_cast" in ab else ab.get("ability2"))
    x_cast = _as_int(ab.get("x_cast") if "x_cast" in ab else ab.get("ultimate"))
    ability_casts = c_cast + q_cast + e_cast + x_cast
    ultimate_casts = x_cast

    # Did player's team win?
    won = False
    teams = match.get("teams")
    if isinstance(teams, Mapping) and my_team:
        t_obj = teams.get(my_team)
        if isinstance(t_obj, Mapping):
            won = bool(t_obj.get("has_won") or t_obj.get("won"))
    elif isinstance(teams, list) and my_team:
        for t_obj in teams:
            if isinstance(t_obj, Mapping) and str(t_obj.get("team_id") or "").strip().lower() == my_team:
                won = bool(t_obj.get("won") or t_obj.get("has_won"))
                break

    # Round-by-round analysis (Ace, Flawless, Clutch, Thrifty, <1s Defuse, fallback damage/abilities)
    aces = flawless = clutches = thrifties = clutch_defuses = 0
    round_damage_sum = 0
    round_ability_sum = 0
    round_ult_sum = 0

    rounds = match.get("rounds")
    if isinstance(rounds, list):
        for rd in rounds:
            if not isinstance(rd, Mapping):
                continue
            win_team = str(rd.get("winning_team") or "").strip().lower()
            team_won_round = bool(my_team and win_team == my_team)
            ceremony = str(rd.get("round_ceremony") or rd.get("ceremony") or "").lower()

            # Check player_stats in this round
            pstats = rd.get("player_stats")
            my_round_kills = 0
            my_team_deaths = 0
            my_team_count = 0
            i_died_in_round = False
            if isinstance(pstats, list):
                killed_puuids: set[str] = set()
                for ps in pstats:
                    if not isinstance(ps, Mapping):
                        continue
                    ke = ps.get("kill_events")
                    if isinstance(ke, list):
                        for k_ev in ke:
                            if isinstance(k_ev, Mapping):
                                vp = str(k_ev.get("victim_puuid") or "").strip()
                                if vp:
                                    killed_puuids.add(vp)
                for ps in pstats:
                    if not isinstance(ps, Mapping):
                        continue
                    p_puuid = str(ps.get("player_puuid") or "").strip()
                    p_team = str(ps.get("player_team") or "").strip().lower()
                    if my_team and p_team == my_team:
                        my_team_count += 1
                        if p_puuid and p_puuid in killed_puuids:
                            my_team_deaths += 1
                    is_me = bool(my_puuid and p_puuid == my_puuid) or (
                        str(ps.get("player_display_name") or "").strip().casefold() == f"{want_name}#{want_tag}"
                    )
                    if is_me:
                        my_round_kills = _as_int(ps.get("kills"))
                        if my_round_kills == 0 and isinstance(ps.get("kill_events"), list):
                            my_round_kills = len(ps["kill_events"])
                        round_damage_sum += _as_int(ps.get("damage") if "damage" in ps else ps.get("damage_made"))
                        rab = ps.get("ability_casts") if isinstance(ps.get("ability_casts"), Mapping) else {}
                        rc = _as_int(rab.get("c_casts") if "c_casts" in rab else rab.get("c_cast"))
                        rq = _as_int(rab.get("q_casts") if "q_casts" in rab else rab.get("q_cast"))
                        re_c = _as_int(rab.get("e_casts") if "e_casts" in rab else rab.get("e_cast"))
                        rx = _as_int(rab.get("x_casts") if "x_casts" in rab else rab.get("x_cast"))
                        round_ability_sum += rc + rq + re_c + rx
                        round_ult_sum += rx
                        if p_puuid and p_puuid in killed_puuids:
                            i_died_in_round = True

            if my_round_kills >= 5:
                aces += 1
            if team_won_round:
                if "flawless" in ceremony:
                    flawless += 1
                if "thrifty" in ceremony:
                    thrifties += 1
                if "clutch" in ceremony and not i_died_in_round and (
                    my_team_count == 0 or my_team_deaths >= my_team_count - 1
                ):
                    clutches += 1

            # Check Spike defuse with < 1 second remaining (defuse_time - plant_time >= 44,000 ms)
            plant_ev = rd.get("plant_events")
            defuse_ev = rd.get("defuse_events")
            if isinstance(plant_ev, Mapping) and isinstance(defuse_ev, Mapping):
                def_by = defuse_ev.get("defused_by")
                if isinstance(def_by, Mapping):
                    def_puuid = str(def_by.get("puuid") or "").strip()
                    def_disp = str(def_by.get("display_name") or "").strip().casefold()
                    is_my_defuse = (my_puuid and def_puuid == my_puuid) or (
                        def_disp == f"{want_name}#{want_tag}"
                    )
                    if is_my_defuse:
                        p_ms = plant_ev.get("plant_time_in_round")
                        d_ms = defuse_ev.get("defuse_time_in_round")
                        if isinstance(p_ms, (int, float)) and isinstance(d_ms, (int, float)):
                            elapsed_ms = float(d_ms) - float(p_ms)
                            if _CLUTCH_DEFUSE_MIN_MS <= elapsed_ms <= _BOMB_TIMER_MS + 500:
                                clutch_defuses += 1

    if damage == 0 and round_damage_sum > 0:
        damage = round_damage_sum
    if ability_casts == 0 and round_ability_sum > 0:
        ability_casts = round_ability_sum
    if ultimate_casts == 0 and round_ult_sum > 0:
        ultimate_casts = round_ult_sum

    return ValorantMatchDelta(
        match_id=match_id,
        played_at=_parse_match_timestamp(meta),
        kills=kills,
        wins=1 if won else 0,
        headshots=headshots,
        damage=damage,
        ability_casts=ability_casts,
        ultimate_casts=ultimate_casts,
        aces=aces,
        flawless=flawless,
        clutches=clutches,
        thrifties=thrifties,
        clutch_defuses=clutch_defuses,
    )


def fetch_valorant_matches(
    *,
    api_key: str,
    region: str,
    name: str,
    tag: str,
    size: int = 10,
    transport: ValorantTransport | None = None,
) -> list[dict[str, Any]]:
    """Fetch recent VALORANT matches from HenrikDev's read-only API."""
    clean_key = (api_key or "").strip()
    if not clean_key:
        raise AdapterError(
            "VALORANT API key is missing. Get a free key from HenrikDev Discord (#get-a-key) "
            "and save it with: achievement-tracker secret set valorant_api_key"
        )
    clean_reg = (region or "").strip().lower()
    if clean_reg not in VALID_VALORANT_REGIONS:
        raise AdapterError(f"region must be one of {sorted(VALID_VALORANT_REGIONS)}")
    clean_name = (name or "").strip()
    clean_tag = (tag or "").strip().lstrip("#")
    if not clean_name or not clean_tag:
        raise AdapterError("Riot Name and Tag are required (e.g. Name + TAG without #)")
    lim = max(1, min(int(size), 20))

    http = transport or UrllibValorantTransport()
    url = (
        f"{_API_BASE}/valorant/v3/matches/{quote(clean_reg)}/"
        f"{quote(clean_name)}/{quote(clean_tag)}?" + urlencode({"size": str(lim)})
    )
    resp = http.get(url, headers={"Authorization": clean_key})
    if resp.status == 401 or resp.status == 403:
        raise AdapterError("VALORANT API key rejected (HTTP 401/403) — check your HenrikDev key")
    if resp.status == 404:
        raise AdapterError(f"Riot ID '{clean_name}#{clean_tag}' not found in region '{clean_reg}'")
    if resp.status == 429:
        raise AdapterError("VALORANT API rate-limited (HTTP 429) — try again in a minute")
    if resp.status != 200:
        raise AdapterError(f"VALORANT API returned HTTP {resp.status}")
    try:
        doc = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError("VALORANT API returned invalid JSON") from exc
    data = doc.get("data") if isinstance(doc, Mapping) else None
    if not isinstance(data, list):
        raise AdapterError("VALORANT API response missing 'data' match list")
    return [m for m in data if isinstance(m, dict)]


def _ensure_valorant_game_and_defs(
    conn: sqlite3.Connection, *, clock: Clock
) -> tuple[int, dict[str, int]]:
    """Return ``(game_id, {normalized_title: achievement_id})`` for VALORANT."""
    existing = find_game_loose(conn, "VALORANT")
    if existing is None:
        gid = add_game(conn, "VALORANT", clock=clock)
    else:
        gid = existing.id

    rows = conn.execute(
        "SELECT id, title FROM achievements WHERE game_id = ? ORDER BY id", (gid,)
    ).fetchall()
    by_norm: dict[str, int] = {}
    for r in rows:
        nt = normalize_achievement_title(str(r["title"] or ""))
        if nt and nt not in by_norm:
            by_norm[nt] = int(r["id"])

    # If the user doesn't have PSN trophies imported for VALORANT yet, seed the 16 definitions
    # so PC-only players still see and unlock the full VALORANT trophy list!
    now_iso = to_iso(clock())
    missing_defs = [t for t in VALORANT_TROPHIES if normalize_achievement_title(t.title) not in by_norm]
    if missing_defs:
        with transaction(conn):
            for t in missing_defs:
                cur = conn.execute(
                    """
                    INSERT INTO achievements
                        (game_id, source, key, title, description, platform, grade, created_at)
                    VALUES (?, 'platform_import', ?, ?, ?, 'valorant', ?, ?)
                    """,
                    (gid, t.key, t.title, t.description, t.grade, now_iso),
                )
                by_norm[normalize_achievement_title(t.title)] = int(cur.lastrowid)
    return gid, by_norm


def sync_valorant_matches(
    conn: sqlite3.Connection,
    *,
    api_key: str,
    data_dir: Path,
    name: str | None = None,
    tag: str | None = None,
    region: str | None = None,
    size: int = 10,
    transport: ValorantTransport | None = None,
    clock: Clock = utc_now,
) -> ValorantSyncSummary:
    """Fetch new VALORANT PC matches, accumulate stats, and unlock satisfied trophies."""
    require_plugin_enabled(
        BUILTIN_MANIFESTS["valorant"],
        data_dir=data_dir,
        required_permission="network:valorant",
    )
    state = load_valorant_state(data_dir)

    use_name = (name if name is not None else state["name"]).strip()
    use_tag = (tag if tag is not None else state["tag"]).strip().lstrip("#")
    use_reg = (region if region is not None else state["region"]).strip().lower() or "eu"
    if not use_name or not use_tag:
        raise AdapterError("Riot ID (name and tag) must be configured before syncing VALORANT")
    if use_reg not in VALID_VALORANT_REGIONS:
        raise AdapterError(f"region must be one of {sorted(VALID_VALORANT_REGIONS)}")

    # Reset accumulated counters if the user switched to a different Riot ID
    prev_id = f"{state['name'].casefold()}#{state['tag'].casefold()}"
    next_id = f"{use_name.casefold()}#{use_tag.casefold()}"
    if state["name"] and prev_id != next_id:
        state["processed_match_ids"] = []
        state["stats"] = _default_stats()

    state["name"] = use_name
    state["tag"] = use_tag
    state["region"] = use_reg

    matches = fetch_valorant_matches(
        api_key=api_key,
        region=use_reg,
        name=use_name,
        tag=use_tag,
        size=size,
        transport=transport,
    )

    seen_ids = set(state["processed_match_ids"])
    new_deltas: list[ValorantMatchDelta] = []
    for m in matches:
        delta = parse_match_for_player(m, name=use_name, tag=use_tag)
        if delta is None or delta.match_id in seen_ids:
            continue
        seen_ids.add(delta.match_id)
        new_deltas.append(delta)

    # Process oldest -> newest so unlock timestamps reflect the earliest crossing match
    new_deltas.sort(key=lambda d: d.played_at or datetime.min.replace(tzinfo=timezone.utc))

    stats = dict(state["stats"])
    crossing_time: dict[str, datetime] = {}
    for d in new_deltas:
        state["processed_match_ids"].append(d.match_id)
        stats["matches"] += 1
        stats["kills"] += d.kills
        stats["wins"] += d.wins
        stats["headshots"] += d.headshots
        stats["damage"] += d.damage
        stats["ability_casts"] += d.ability_casts
        stats["ultimate_casts"] += d.ultimate_casts
        stats["aces"] += d.aces
        stats["flawless"] += d.flawless
        stats["clutches"] += d.clutches
        stats["thrifties"] += d.thrifties
        stats["clutch_defuses"] += d.clutch_defuses
        when = d.played_at or clock()
        for t in VALORANT_TROPHIES:
            if t.stat_key and t.key not in crossing_time and stats[t.stat_key] >= t.target:
                crossing_time[t.key] = when

    state["stats"] = stats
    state["last_synced_at"] = to_iso(clock())
    save_valorant_state(data_dir, state)

    gid, by_norm = _ensure_valorant_game_and_defs(conn, clock=clock)
    now_iso = to_iso(clock())
    newly_unlocked = 0
    already_unlocked = 0
    unlocked_titles: list[str] = []

    stat_units = {
        "kills": "kills",
        "wins": "wins",
        "headshots": "headshots",
        "damage": "damage",
        "ability_casts": "abilities",
        "ultimate_casts": "ultimates",
        "aces": "aces",
        "flawless": "flawless",
        "clutches": "clutches",
        "thrifties": "thrifties",
        "clutch_defuses": "<1s defuses",
    }

    with transaction(conn):
        for t in VALORANT_TROPHIES:
            aid = by_norm.get(normalize_achievement_title(t.title))
            if aid is None:
                continue
            if t.stat_key:
                cur_val = float(min(t.target, stats.get(t.stat_key, 0)))
                conn.execute(
                    """
                    UPDATE achievements
                    SET progress_current = ?, progress_target = ?, progress_unit = ?
                    WHERE id = ?
                    """,
                    (cur_val, float(t.target), stat_units.get(t.stat_key, t.stat_key), aid),
                )
            if not t.stat_key or stats.get(t.stat_key, 0) < t.target:
                continue
            existing_u = conn.execute(
                "SELECT verification_level FROM achievement_unlocks WHERE achievement_id = ?",
                (aid,),
            ).fetchone()
            if existing_u is not None:
                # Upgrade a temporary self_reported checkmark to verified rule_derived!
                if str(existing_u["verification_level"] or "") == "self_reported":
                    when_iso = to_iso(crossing_time.get(t.key) or clock())
                    conn.execute(
                        """
                        UPDATE achievement_unlocks
                        SET unlocked_at = ?, recorded_at = ?, verification_level = 'rule_derived',
                            origin = 'rules_engine'
                        WHERE achievement_id = ?
                        """,
                        (when_iso, now_iso, aid),
                    )
                    newly_unlocked += 1
                    unlocked_titles.append(t.title)
                else:
                    already_unlocked += 1
                continue

            when_iso = to_iso(crossing_time.get(t.key) or clock())
            conn.execute(
                """
                INSERT INTO achievement_unlocks
                    (achievement_id, unlocked_at, recorded_at, verification_level, origin)
                VALUES (?, ?, ?, 'rule_derived', 'rules_engine')
                """,
                (aid, when_iso, now_iso),
            )
            newly_unlocked += 1
            unlocked_titles.append(t.title)

    if newly_unlocked > 0:
        sync_derived_platinums(conn, game_id=gid, clock=clock)

    return ValorantSyncSummary(
        game_id=gid,
        matches_fetched=len(matches),
        new_matches_processed=len(new_deltas),
        newly_unlocked=newly_unlocked,
        already_unlocked=already_unlocked,
        unlocked_titles=tuple(unlocked_titles),
        stats=stats,
        region=use_reg,
        riot_id=f"{use_name}#{use_tag}",
    )
