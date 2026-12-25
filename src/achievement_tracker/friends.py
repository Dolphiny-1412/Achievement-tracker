"""Zero-account friend profile snapshots & side-by-side trophy comparison.

Privacy & safety guarantees:
* Exported snapshots contain ONLY public achievement/gaming summary data
  (display name, level/rank/XP, trophy counts, per-game completion %, playtime
  hours, rarest unlocks, and unlocked achievement titles for mutual diffing).
* NEVER exports secrets, tokens, credentials, local file paths, drive letters,
  hidden games, or non-game apps.
* Imported snapshots are strictly validated (size cap <= 2 MiB, schema version
  check, sanitized strings/numbers) and stored read-only in ``friend_profiles``.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .db import transaction
from .dedup import load_deduplicated_achievements
from .playtime import combine_game_playtime, load_all_platform_playtime_with_synced
from .registry import canonical_title_key
from .scoring import effective_grade, load_profile_score
from .settings import load_user_settings
from .timeutil import Clock, to_iso, utc_now

SNAPSHOT_VERSION = 1
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024


class FriendSnapshotError(ValueError):
    """Malformed, unsupported, or oversized profile snapshot."""


@dataclass(frozen=True)
class FriendProfileSummary:
    id: int
    display_name: str
    exported_at: str
    level: int
    rank_title: str
    total_xp: int
    total_unlocked: int
    platinums: int
    games_count: int
    imported_at: str


def export_profile_snapshot(
    conn: sqlite3.Connection,
    *,
    data_dir: Path | None = None,
    display_name: str | None = None,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Build a sanitized, zero-secret profile snapshot JSON dict for sharing with friends."""
    settings = load_user_settings(data_dir) if data_dir is not None else None
    saved_name = settings.profile_name if settings is not None else ""
    name = (display_name or saved_name or "Player").strip()[:48] or "Player"
    now_iso = to_iso(clock())

    score = load_profile_score(conn)
    dedup_rows = load_deduplicated_achievements(conn)

    # Visible real games only (never hidden games or non-game apps!)
    visible_games = conn.execute(
        """
        SELECT id, name, user_rating
        FROM games
        WHERE coalesce(category, 'game') = 'game' AND coalesce(hidden, 0) = 0
        ORDER BY name COLLATE NOCASE
        """
    ).fetchall()
    visible_ids = {int(r["id"]) for r in visible_games}

    # External IDs (steam AppID + psn NPWR only, for rock-solid mutual matching)
    steam_by_gid: dict[int, str] = {}
    psn_by_gid: dict[int, str] = {}
    for e in conn.execute("SELECT game_id, platform, external_id FROM game_external_ids"):
        gid = int(e["game_id"])
        if gid not in visible_ids:
            continue
        plat = str(e["platform"]).lower()
        if plat == "steam" and gid not in steam_by_gid:
            steam_by_gid[gid] = str(e["external_id"])
        elif plat == "psn" and gid not in psn_by_gid:
            psn_by_gid[gid] = str(e["external_id"])

    # Playtime per visible game (combined PC + external, rounded to 0.1h)
    local_secs_by_gid: dict[int, float] = {}
    for s in conn.execute("SELECT game_id, started_at, ended_at FROM sessions WHERE ended_at IS NOT NULL"):
        gid = int(s["game_id"])
        if gid not in visible_ids:
            continue
        from .timeutil import from_iso

        try:
            dt = max(0.0, (from_iso(s["ended_at"]) - from_iso(s["started_at"])).total_seconds())
            local_secs_by_gid[gid] = local_secs_by_gid.get(gid, 0.0) + dt
        except ValueError:
            pass
    ext_playtime = load_all_platform_playtime_with_synced(conn)

    # Per-game achievement stats + unlocked titles (for mutual trophy diff)
    by_gid: dict[int, dict[str, Any]] = {}
    rarest_pool: list[dict[str, Any]] = []
    trophy_counts = {"platinum": 0, "gold": 0, "silver": 0, "bronze": 0}
    total_unlocked = 0

    for a in dedup_rows:
        gid = a.get("game_id")
        if gid is None or int(gid) not in visible_ids:
            continue
        gid = int(gid)
        bucket = by_gid.setdefault(
            gid,
            {
                "total": 0,
                "unlocked": 0,
                "has_platinum": False,
                "unlocked_titles": [],
            },
        )
        bucket["total"] += 1
        if a.get("unlocked"):
            total_unlocked += 1
            bucket["unlocked"] += 1
            g_eff, _inf = effective_grade(a.get("grade"), a.get("rarity_percent"))
            if g_eff in trophy_counts:
                trophy_counts[g_eff] += 1
            if g_eff == "platinum":
                bucket["has_platinum"] = True
            title_s = str(a.get("title") or "").strip()
            if title_s and len(bucket["unlocked_titles"]) < 200:
                bucket["unlocked_titles"].append(title_s)
            rp = a.get("rarity_percent")
            if isinstance(rp, (int, float)) and 0.0 < float(rp) <= 100.0:
                rarest_pool.append(
                    {
                        "title": title_s,
                        "game_name": str(a.get("game_name") or ""),
                        "rarity_percent": round(float(rp), 2),
                        "grade": g_eff or "bronze",
                    }
                )

    rarest_pool.sort(key=lambda x: (x["rarity_percent"], x["title"].lower()))
    games_payload: list[dict[str, Any]] = []
    for g in visible_games:
        gid = int(g["id"])
        gname = str(g["name"])
        st = by_gid.get(gid)
        ext_map = {k: v[0] for k, v in ext_playtime.get(gid, {}).items()}
        comb_secs, _bd = combine_game_playtime(local_secs_by_gid.get(gid, 0.0), ext_map)
        hrs = round(comb_secs / 3600.0, 1)
        tot = st["total"] if st else 0
        unl = st["unlocked"] if st else 0
        if tot == 0 and hrs <= 0:
            continue
        pct = round((unl / tot) * 100.0, 1) if tot > 0 else 0.0
        raw_rating = g["user_rating"]
        user_rating = int(raw_rating) if isinstance(raw_rating, int) and 1 <= raw_rating <= 10 else None
        games_payload.append(
            {
                "name": gname,
                "canonical_key": canonical_title_key(gname),
                "steam_appid": steam_by_gid.get(gid),
                "psn_id": psn_by_gid.get(gid),
                "unlocked": unl,
                "total": tot,
                "percent": pct,
                "has_platinum": bool(st and st["has_platinum"]),
                "playtime_hours": hrs,
                "user_rating": user_rating,
                "unlocked_titles": st["unlocked_titles"] if st else [],
            }
        )

    return {
        "snapshot_version": SNAPSHOT_VERSION,
        "display_name": name,
        "exported_at": now_iso,
        "profile": {
            "level": score.level,
            "rank_title": score.rank,
            "total_xp": score.total_xp,
            "total_unlocked": total_unlocked,
            "platinums": trophy_counts["platinum"],
            "completed_games": score.completed_games,
            "trophy_counts": trophy_counts,
            "games_count": len(games_payload),
        },
        "rarest_unlocks": rarest_pool[:10],
        "games": games_payload,
    }


def _validate_snapshot(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise FriendSnapshotError("snapshot must be a JSON object")
    if raw.get("snapshot_version") != SNAPSHOT_VERSION:
        raise FriendSnapshotError(
            f"unsupported snapshot_version {raw.get('snapshot_version')!r} (expected {SNAPSHOT_VERSION})"
        )
    name = str(raw.get("display_name") or "").strip()[:48]
    if not name:
        raise FriendSnapshotError("snapshot display_name must not be empty")
    exported_at = str(raw.get("exported_at") or "").strip() or to_iso(utc_now())
    prof = raw.get("profile")
    if not isinstance(prof, Mapping):
        raise FriendSnapshotError("snapshot missing profile object")
    games_raw = raw.get("games")
    if not isinstance(games_raw, list):
        raise FriendSnapshotError("snapshot missing games list")

    clean_games: list[dict[str, Any]] = []
    for g in games_raw[:5000]:
        if not isinstance(g, Mapping):
            continue
        gname = str(g.get("name") or "").strip()[:160]
        if not gname:
            continue
        tot = max(0, int(g.get("total") or 0))
        unl = max(0, min(tot if tot > 0 else 10000, int(g.get("unlocked") or 0)))
        hrs = max(0.0, round(float(g.get("playtime_hours") or 0.0), 1))
        pct = round((unl / tot) * 100.0, 1) if tot > 0 else 0.0
        raw_titles = g.get("unlocked_titles") or []
        titles = [str(t).strip()[:120] for t in raw_titles[:200] if isinstance(t, str) and t.strip()]
        raw_ur = g.get("user_rating")
        clean_ur: int | None = None
        if raw_ur is not None and not isinstance(raw_ur, bool):
            try:
                ival = int(raw_ur)
                if 1 <= ival <= 10:
                    clean_ur = ival
            except (TypeError, ValueError):
                clean_ur = None
        clean_games.append(
            {
                "name": gname,
                "canonical_key": str(g.get("canonical_key") or canonical_title_key(gname)),
                "steam_appid": str(g["steam_appid"]).strip() if g.get("steam_appid") else None,
                "psn_id": str(g["psn_id"]).strip() if g.get("psn_id") else None,
                "unlocked": unl,
                "total": tot,
                "percent": pct,
                "has_platinum": bool(g.get("has_platinum")),
                "playtime_hours": hrs,
                "user_rating": clean_ur,
                "unlocked_titles": titles,
            }
        )

    rarest_raw = raw.get("rarest_unlocks") or []
    clean_rarest: list[dict[str, Any]] = []
    if isinstance(rarest_raw, list):
        for r in rarest_raw[:15]:
            if not isinstance(r, Mapping):
                continue
            rt = str(r.get("title") or "").strip()[:120]
            if not rt:
                continue
            clean_rarest.append(
                {
                    "title": rt,
                    "game_name": str(r.get("game_name") or "").strip()[:120],
                    "rarity_percent": round(max(0.0, min(100.0, float(r.get("rarity_percent") or 0.0))), 2),
                    "grade": str(r.get("grade") or "bronze").strip().lower(),
                }
            )

    tc_raw = prof.get("trophy_counts") if isinstance(prof.get("trophy_counts"), Mapping) else {}
    trophy_counts = {
        k: max(0, int(tc_raw.get(k) or 0))
        for k in ("platinum", "gold", "silver", "bronze")
    }
    platinums = max(trophy_counts["platinum"], max(0, int(prof.get("platinums") or 0)))
    return {
        "snapshot_version": SNAPSHOT_VERSION,
        "display_name": name,
        "exported_at": exported_at,
        "profile": {
            "level": max(1, int(prof.get("level") or 1)),
            "rank_title": str(prof.get("rank_title") or "Explorer").strip()[:48],
            "total_xp": max(0, int(prof.get("total_xp") or 0)),
            "total_unlocked": max(0, int(prof.get("total_unlocked") or 0)),
            "platinums": platinums,
            "completed_games": max(0, int(prof.get("completed_games") or 0)),
            "trophy_counts": trophy_counts,
            "games_count": len(clean_games),
        },
        "rarest_unlocks": clean_rarest,
        "games": clean_games,
    }


def import_friend_snapshot(
    conn: sqlite3.Connection,
    snapshot: Mapping[str, Any] | str | bytes,
    *,
    clock: Clock = utc_now,
) -> FriendProfileSummary:
    """Validate and upsert a friend's exported profile snapshot."""
    if isinstance(snapshot, bytes):
        if len(snapshot) > MAX_SNAPSHOT_BYTES:
            raise FriendSnapshotError("snapshot file exceeds 2 MiB limit")
        try:
            doc = json.loads(snapshot.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FriendSnapshotError(f"invalid JSON snapshot: {exc}") from exc
    elif isinstance(snapshot, str):
        if len(snapshot.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            raise FriendSnapshotError("snapshot exceeds 2 MiB limit")
        try:
            doc = json.loads(snapshot)
        except json.JSONDecodeError as exc:
            raise FriendSnapshotError(f"invalid JSON snapshot: {exc}") from exc
    else:
        doc = snapshot

    clean = _validate_snapshot(doc)
    encoded = json.dumps(clean, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        raise FriendSnapshotError("snapshot exceeds 2 MiB limit")
    now_iso = to_iso(clock())
    prof = clean["profile"]

    with transaction(conn):
        conn.execute(
            """
            INSERT INTO friend_profiles (
                display_name, exported_at, level, rank_title, total_xp,
                total_unlocked, platinums, games_count, snapshot_json, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(display_name) DO UPDATE SET
                exported_at    = excluded.exported_at,
                level          = excluded.level,
                rank_title     = excluded.rank_title,
                total_xp       = excluded.total_xp,
                total_unlocked = excluded.total_unlocked,
                platinums      = excluded.platinums,
                games_count    = excluded.games_count,
                snapshot_json  = excluded.snapshot_json,
                imported_at    = excluded.imported_at
            """,
            (
                clean["display_name"],
                clean["exported_at"],
                prof["level"],
                prof["rank_title"],
                prof["total_xp"],
                prof["total_unlocked"],
                prof["platinums"],
                prof["games_count"],
                encoded,
                now_iso,
            ),
        )
        row = conn.execute(
            "SELECT * FROM friend_profiles WHERE display_name = ? COLLATE NOCASE",
            (clean["display_name"],),
        ).fetchone()
    return FriendProfileSummary(
        id=int(row["id"]),
        display_name=str(row["display_name"]),
        exported_at=str(row["exported_at"]),
        level=int(row["level"]),
        rank_title=str(row["rank_title"]),
        total_xp=int(row["total_xp"]),
        total_unlocked=int(row["total_unlocked"]),
        platinums=int(row["platinums"]),
        games_count=int(row["games_count"]),
        imported_at=str(row["imported_at"]),
    )


def list_friend_profiles(conn: sqlite3.Connection) -> list[FriendProfileSummary]:
    try:
        rows = conn.execute(
            """
            SELECT id, display_name, exported_at, level, rank_title, total_xp,
                   total_unlocked, platinums, games_count, imported_at
            FROM friend_profiles
            ORDER BY total_xp DESC, display_name COLLATE NOCASE
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        FriendProfileSummary(
            id=int(r["id"]),
            display_name=str(r["display_name"]),
            exported_at=str(r["exported_at"]),
            level=int(r["level"]),
            rank_title=str(r["rank_title"]),
            total_xp=int(r["total_xp"]),
            total_unlocked=int(r["total_unlocked"]),
            platinums=int(r["platinums"]),
            games_count=int(r["games_count"]),
            imported_at=str(r["imported_at"]),
        )
        for r in rows
    ]


def delete_friend_profile(conn: sqlite3.Connection, friend_id: int) -> str:
    with transaction(conn):
        row = conn.execute(
            "SELECT display_name FROM friend_profiles WHERE id = ?", (friend_id,)
        ).fetchone()
        if row is None:
            raise FriendSnapshotError(f"no friend profile with id {friend_id}")
        conn.execute("DELETE FROM friend_profiles WHERE id = ?", (friend_id,))
        return str(row["display_name"])


def compare_with_friend(
    conn: sqlite3.Connection,
    friend_id: int,
    *,
    data_dir: Path | None = None,
    clock: Clock = utc_now,
) -> dict[str, Any]:
    """Build a head-to-head comparison between your live profile and an imported friend snapshot."""
    row = conn.execute(
        "SELECT id, display_name, snapshot_json, imported_at FROM friend_profiles WHERE id = ?",
        (friend_id,),
    ).fetchone()
    if row is None:
        raise FriendSnapshotError(f"no friend profile with id {friend_id}")
    friend_snap = json.loads(str(row["snapshot_json"]))
    me_snap = export_profile_snapshot(conn, data_dir=data_dir, clock=clock)

    # Index my games by steam_appid, psn_id, and canonical_key
    me_by_steam: dict[str, dict[str, Any]] = {}
    me_by_psn: dict[str, dict[str, Any]] = {}
    me_by_canon: dict[str, dict[str, Any]] = {}
    for g in me_snap["games"]:
        if g.get("steam_appid"):
            me_by_steam[str(g["steam_appid"])] = g
        if g.get("psn_id"):
            me_by_psn[str(g["psn_id"])] = g
        ck = g.get("canonical_key") or canonical_title_key(g["name"])
        if ck:
            me_by_canon[ck] = g

    mutual_games: list[dict[str, Any]] = []
    me_leads = 0
    friend_leads = 0
    tied = 0
    seen_my_keys: set[str] = set()

    for fg in friend_snap.get("games") or []:
        mg = None
        if fg.get("steam_appid") and str(fg["steam_appid"]) in me_by_steam:
            mg = me_by_steam[str(fg["steam_appid"])]
        elif fg.get("psn_id") and str(fg["psn_id"]) in me_by_psn:
            mg = me_by_psn[str(fg["psn_id"])]
        else:
            ck = fg.get("canonical_key") or canonical_title_key(fg.get("name", ""))
            if ck and ck in me_by_canon:
                mg = me_by_canon[ck]
        if mg is None:
            continue
        dedup_key = mg["canonical_key"] or mg["name"].lower()
        if dedup_key in seen_my_keys:
            continue
        seen_my_keys.add(dedup_key)

        my_pct = float(mg["percent"])
        fr_pct = float(fg["percent"])
        if my_pct > fr_pct:
            leader = "me"
            me_leads += 1
        elif fr_pct > my_pct:
            leader = "friend"
            friend_leads += 1
        else:
            leader = "tie"
            tied += 1

        my_titles = {t.lower(): t for t in (mg.get("unlocked_titles") or [])}
        fr_titles = {t.lower(): t for t in (fg.get("unlocked_titles") or [])}
        only_me = [my_titles[k] for k in sorted(set(my_titles) - set(fr_titles))][:6]
        only_friend = [fr_titles[k] for k in sorted(set(fr_titles) - set(my_titles))][:6]

        mutual_games.append(
            {
                "name": mg["name"],
                "my_unlocked": mg["unlocked"],
                "my_total": mg["total"],
                "my_percent": my_pct,
                "my_platinum": mg["has_platinum"],
                "my_hours": mg["playtime_hours"],
                "my_rating": mg.get("user_rating"),
                "friend_unlocked": fg["unlocked"],
                "friend_total": fg["total"],
                "friend_percent": fr_pct,
                "friend_platinum": fg["has_platinum"],
                "friend_hours": fg["playtime_hours"],
                "friend_rating": fg.get("user_rating"),
                "leader": leader,
                "only_me_sample": only_me,
                "only_friend_sample": only_friend,
            }
        )

    mutual_games.sort(
        key=lambda x: (
            -(max(x["my_unlocked"], x["friend_unlocked"]) > 0),
            -(x["my_percent"] + x["friend_percent"]),
            x["name"].lower(),
        )
    )

    return {
        "friend_id": int(row["id"]),
        "imported_at": str(row["imported_at"]),
        "me": {
            "display_name": me_snap["display_name"],
            **me_snap["profile"],
            "rarest_unlocks": me_snap["rarest_unlocks"][:5],
        },
        "friend": {
            "display_name": friend_snap["display_name"],
            "exported_at": friend_snap.get("exported_at"),
            **friend_snap["profile"],
            "rarest_unlocks": (friend_snap.get("rarest_unlocks") or [])[:5],
        },
        "mutual_summary": {
            "mutual_games_count": len(mutual_games),
            "me_leads": me_leads,
            "friend_leads": friend_leads,
            "tied": tied,
        },
        "mutual_games": mutual_games,
    }
