"""Cross-platform achievement deduplication for unified game views.

Why this exists:
* A unified game can link to multiple official platforms at once (for example,
  both PSN trophies and Steam achievements for ELDEN RING, God of War, or
  Zenless Zone Zero).
* Raw rows are kept untouched in SQLite so per-platform history, timestamps,
  and filters (``platform=psn`` vs ``platform=steam``) stay 100% lossless.
* When viewing a unified ("all platforms") summary, score, or achievement list,
  :func:`deduplicate_catalog_rows` collapses matching ``platform_import`` rows
  across *different* platforms for the same ``game_id`` into a single card:
  - Unlocked if earned on **any** platform (keeps earliest ``unlocked_at``).
  - Keeps trophy ``grade`` (Platinum/Gold/Silver/Bronze) when any platform
    provides one (e.g. PSN grade combined with Steam progress).
  - Never merges two distinct achievements from the *same* platform.
  - Never merges ``tracker_auto``, ``tracker_manual``, ``game_connector``, or
    ``emulator`` with ``platform_import`` (strict provenance separation).
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from typing import Any, Mapping, Sequence

_PUNCT_RE = re.compile(r"[^a-z0-9]+")
_GRADE_RANK = {"platinum": 0, "gold": 1, "silver": 2, "bronze": 3}
_PLATFORM_ORDER: Mapping[str, int] = {
    "steam": 0,
    "psn": 1,
    "xbox": 2,
    "epic": 3,
    "gog": 4,
    "retroachievements": 5,
    "ps4": 6,
    "ps3": 7,
}


def sort_platforms(platforms: Sequence[str]) -> list[str]:
    """Return deduplicated lowercase platform codes in consistent display order."""
    unique = {str(p).strip().lower() for p in platforms if p and str(p).strip()}
    return sorted(unique, key=lambda p: (_PLATFORM_ORDER.get(p, 99), p))


def normalize_achievement_title(title: str | None) -> str:
    """Normalize an achievement title for safe cross-platform matching."""
    if not title:
        return ""
    s = (
        title.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("™", "")
        .replace("®", "")
        .replace("©", "")
    )
    # Fold accented Latin characters (e.g., É -> E) so PSN/Steam/Xbox/Epic titles match reliably.
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    return _PUNCT_RE.sub(" ", s.casefold()).strip()


def _pick_primary_rank(row: Mapping[str, Any]) -> tuple[int, int, int, int]:
    """Lower tuple wins when selecting the canonical display row for a group."""
    grade = (row.get("grade") or "").strip().lower()
    has_grade = 0 if grade in _GRADE_RANK else 1
    has_icon = 0 if row.get("icon_path") or row.get("icon") else 1
    is_unlocked = 0 if row.get("unlocked") else 1
    aid = int(row.get("achievement_id") or row.get("id") or 0)
    return (has_grade, has_icon, is_unlocked, aid)


def deduplicate_catalog_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collapse cross-platform ``platform_import`` duplicates into single unified items.

    Each input mapping should contain at least ``id``/``achievement_id``,
    ``game_id``, ``source``, ``platform``, ``title``, and ``unlocked``/``unlocked_at``.
    Returns new dicts with added ``platforms`` and ``unlocked_platforms`` lists.
    """
    groups: list[list[dict[str, Any]]] = []
    # Map (game_id, norm_title) -> list of group indices (only for platform_import)
    index_by_key: dict[tuple[int, str], list[int]] = {}

    for raw in rows:
        item = dict(raw)
        is_unlocked = (
            bool(item["unlocked"])
            if "unlocked" in item
            else (item.get("unlocked_at") is not None)
        )
        item["unlocked"] = is_unlocked
        gid = item.get("game_id")
        source = str(item.get("source") or "")
        plat = (str(item.get("platform") or "").strip().lower()) or None
        norm_title = normalize_achievement_title(str(item.get("title") or ""))

        placed = False
        if source == "platform_import" and gid is not None and plat and norm_title:
            gkey = (int(gid), norm_title)
            for gidx in index_by_key.get(gkey, ()):
                existing_plats = {
                    (str(x.get("platform") or "").strip().lower())
                    for x in groups[gidx]
                }
                # Only collapse across DIFFERENT platforms (never collapse two trophies on the same platform).
                if plat not in existing_plats:
                    groups[gidx].append(item)
                    placed = True
                    break
            if not placed:
                gidx = len(groups)
                groups.append([item])
                index_by_key.setdefault(gkey, []).append(gidx)
        else:
            groups.append([item])

    merged: list[dict[str, Any]] = []
    for grp in groups:
        if len(grp) == 1:
            one = grp[0]
            plat = (str(one.get("platform") or "").strip().lower()) or None
            one["platforms"] = [plat] if plat else []
            one["unlocked_platforms"] = [plat] if (plat and one["unlocked"]) else []
            merged.append(one)
            continue

        primary = dict(min(grp, key=_pick_primary_rank))
        plats = sort_platforms(
            [
                str(x.get("platform"))
                for x in grp
                if x.get("platform") and str(x.get("platform")).strip()
            ]
        )
        unlocked_rows = [x for x in grp if x["unlocked"]]
        unlocked_plats = sort_platforms(
            [
                str(x.get("platform"))
                for x in unlocked_rows
                if x.get("platform") and str(x.get("platform")).strip()
            ]
        )
        primary["platforms"] = plats
        primary["unlocked_platforms"] = unlocked_plats
        primary["unlocked"] = bool(unlocked_rows)

        if unlocked_rows:
            dated = [x for x in unlocked_rows if x.get("unlocked_at")]
            earliest = min(dated, key=lambda x: str(x["unlocked_at"])) if dated else unlocked_rows[0]
            primary["unlocked_at"] = earliest.get("unlocked_at")
            primary["verification_level"] = earliest.get("verification_level") or primary.get(
                "verification_level"
            )
            primary["origin"] = earliest.get("origin") or primary.get("origin")
        else:
            primary["unlocked_at"] = None

        # Best available grade (e.g., PSN Platinum/Gold/Silver/Bronze over ungraded Steam)
        graded = [
            str(x.get("grade")).strip().lower()
            for x in grp
            if x.get("grade") and str(x.get("grade")).strip().lower() in _GRADE_RANK
        ]
        if graded:
            primary["grade"] = min(graded, key=lambda g: _GRADE_RANK[g])

        # Rarest available global rarity percentage across linked platforms
        rarities = [
            float(x["rarity_percent"])
            for x in grp
            if x.get("rarity_percent") is not None
        ]
        if rarities:
            primary["rarity_percent"] = round(min(rarities), 2)

        # Best non-empty description
        descs = [str(x["description"]).strip() for x in grp if x.get("description") and str(x["description"]).strip()]
        if descs and not primary.get("description"):
            primary["description"] = max(descs, key=len)

        # Best locally cached icon
        if not primary.get("icon_path"):
            for x in grp:
                if x.get("icon_path"):
                    primary["icon_path"] = x["icon_path"]
                    break
        if not primary.get("icon_locked_path"):
            for x in grp:
                if x.get("icon_locked_path"):
                    primary["icon_locked_path"] = x["icon_locked_path"]
                    break
        if not primary.get("icon"):
            for x in grp:
                if x.get("icon"):
                    primary["icon"] = x["icon"]
                    break

        # Merge spoiler/hint metadata safely
        if "is_hidden" in primary:
            primary["is_hidden"] = any(bool(x.get("is_hidden")) for x in grp)
        if "missable" in primary:
            primary["missable"] = any(bool(x.get("missable")) for x in grp)
        if "hint_tags" in primary:
            tags: set[str] = set()
            for x in grp:
                for t in x.get("hint_tags") or ():
                    tags.add(str(t))
            primary["hint_tags"] = sorted(tags)
        if "hint_tiers_available" in primary:
            tiers: set[int] = set()
            for x in grp:
                for t in x.get("hint_tiers_available") or ():
                    tiers.add(int(t))
            primary["hint_tiers_available"] = sorted(tiers)

        merged.append(primary)
    return merged


def load_deduplicated_achievements(
    conn: sqlite3.Connection, *, game_id: int | None = None
) -> list[dict[str, Any]]:
    """Load achievements + unlock state from SQLite and deduplicate cross-platform pairs."""
    where = " WHERE a.game_id = ?" if game_id is not None else ""
    params = (game_id,) if game_id is not None else ()
    rows = conn.execute(
        f"""
        SELECT a.id AS achievement_id, a.game_id, a.key, a.title, a.description,
               a.source, a.platform, a.grade, a.rarity_percent, a.icon_path, a.icon_locked_path,
               a.is_hidden, a.missable, a.hint_tags,
               u.unlocked_at, u.verification_level, u.origin
        FROM achievements a
        LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
        {where}
        ORDER BY a.game_id, a.id
        """,
        params,
    ).fetchall()
    return deduplicate_catalog_rows([dict(r) for r in rows])
