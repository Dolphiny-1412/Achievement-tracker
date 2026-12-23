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

_PUNCT_RE = re.compile(r"[^a-z0-9+]+")
_GRADE_RANK = {"platinum": 0, "gold": 1, "silver": 2, "bronze": 3}


def _apply_effective_grade(item: dict[str, Any]) -> None:
    """Fill rarity-derived Gold/Silver/Bronze grade when no official grade exists."""
    raw = str(item.get("grade") or "").strip().lower() or None
    if raw in _GRADE_RANK:
        item["grade"] = raw
        item["grade_inferred"] = False
        return
    rp = item.get("rarity_percent")
    if rp is not None:
        pct = float(rp)
        item["grade"] = "gold" if pct < 10.0 else ("silver" if pct < 35.0 else "bronze")
        item["grade_inferred"] = True
    else:
        item["grade"] = None
        item["grade_inferred"] = False
_PLATFORM_ORDER: Mapping[str, int] = {
    "psn": 0,
    "steam": 1,
    "xbox": 2,
    "epic": 3,
    "gog": 4,
    "retroachievements": 5,
    "ps4": 6,
    "ps3": 7,
}
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+")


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


def _strip_article(norm_title: str) -> str:
    stripped = _LEADING_ARTICLE_RE.sub("", norm_title).strip()
    return stripped or norm_title


def _pick_primary_rank(row: Mapping[str, Any]) -> tuple[int, int, int, int, int]:
    """Lower tuple wins when selecting the canonical display row for a group.

    PSN is prioritized as primary on cross-platform games (e.g., PSN + Steam)
    because PSN provides structured Platinum/Gold/Silver/Bronze trophy grades.
    """
    plat = (str(row.get("platform") or "").strip().lower())
    is_psn = 0 if plat == "psn" else 1
    grade = (row.get("grade") or "").strip().lower()
    has_grade = 0 if grade in _GRADE_RANK else 1
    has_icon = 0 if row.get("icon_path") or row.get("icon") else 1
    is_unlocked = 0 if row.get("unlocked") else 1
    aid = int(row.get("achievement_id") or row.get("id") or 0)
    return (is_psn, has_grade, has_icon, is_unlocked, aid)


def _catalog_list_id(row: Mapping[str, Any]) -> tuple[str, str]:
    """Identify the specific trophy/achievement list so multi-gen stacks (PS4 + PS5) can unify
    while distinct achievements within the same list never collapse."""
    plat = str(row.get("platform") or "").strip().lower()
    raw_key = str(row.get("key") or "").strip()
    if plat == "psn" and raw_key.lower().startswith("psn_") and raw_key.count("_") >= 3:
        np_id = "_".join(raw_key.split("_")[1:-1]).upper()
        return (plat, np_id)
    return (plat, "")


def deduplicate_catalog_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collapse cross-platform and multi-list (e.g. PS4 + PS5) ``platform_import`` duplicates.

    Each input mapping should contain at least ``id``/``achievement_id``,
    ``game_id``, ``source``, ``platform``, ``title``, and ``unlocked``/``unlocked_at``.
    Returns new dicts with added ``platforms`` and ``unlocked_platforms`` lists.
    """
    groups: list[list[dict[str, Any]]] = []
    # Map (game_id, norm_title) -> list of group indices (only for platform_import)
    index_by_key: dict[tuple[int, str], list[int]] = {}
    # Map (game_id, article_stripped_title) -> list of group indices
    index_by_loose_title: dict[tuple[int, str], list[int]] = {}
    # Map (game_id, norm_desc) -> list of group indices (for >=12-char descriptions)
    index_by_desc: dict[tuple[int, str], list[int]] = {}
    # Map (game_id, ach_key.casefold()) -> group index (only for platform_import)
    index_by_ach_key: dict[tuple[int, str], int] = {}
    index_by_norm_ach_key: dict[tuple[int, str], int] = {}
    deferred_connectors: list[dict[str, Any]] = []

    def _try_place(
        cand_indices: Sequence[int], list_id: tuple[str, str], item: dict[str, Any]
    ) -> int | None:
        for gidx in cand_indices:
            existing_lists = {_catalog_list_id(x) for x in groups[gidx]}
            # Collapse across different platforms or distinct PSN trophy lists (e.g. PS4 + PS5),
            # never collapsing two distinct achievements from the exact same catalog list.
            if list_id not in existing_lists:
                groups[gidx].append(item)
                return gidx
        return None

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
        list_id = _catalog_list_id(item)
        norm_title = normalize_achievement_title(str(item.get("title") or ""))
        loose_title = _strip_article(norm_title) if norm_title else ""
        norm_desc = normalize_achievement_title(str(item.get("description") or ""))
        if len(norm_desc) < 12:
            norm_desc = ""
        raw_key = str(item.get("key") or "").strip().casefold()

        if source == "platform_import" and gid is not None and plat and norm_title:
            gkey = (int(gid), norm_title)
            lkey = (int(gid), loose_title)
            dkey = (int(gid), norm_desc) if norm_desc else None
            placed_idx = _try_place(index_by_key.get(gkey, ()), list_id, item)
            if placed_idx is None and loose_title:
                placed_idx = _try_place(index_by_loose_title.get(lkey, ()), list_id, item)
            if placed_idx is None and dkey is not None:
                placed_idx = _try_place(index_by_desc.get(dkey, ()), list_id, item)
            if placed_idx is None:
                placed_idx = len(groups)
                groups.append([item])
            index_by_key.setdefault(gkey, [])
            if placed_idx not in index_by_key[gkey]:
                index_by_key[gkey].append(placed_idx)
            if loose_title:
                index_by_loose_title.setdefault(lkey, [])
                if placed_idx not in index_by_loose_title[lkey]:
                    index_by_loose_title[lkey].append(placed_idx)
            if dkey is not None:
                index_by_desc.setdefault(dkey, [])
                if placed_idx not in index_by_desc[dkey]:
                    index_by_desc[dkey].append(placed_idx)
            if raw_key:
                index_by_ach_key.setdefault((int(gid), raw_key), placed_idx)
                norm_k = re.sub(r"[^a-z0-9]+", "", raw_key)
                if norm_k:
                    index_by_norm_ach_key.setdefault((int(gid), norm_k), placed_idx)
        elif source == "game_connector" and gid is not None:
            deferred_connectors.append(item)
        else:
            groups.append([item])

    # Match game_connector rows (e.g., watched local achievements.json) onto their corresponding
    # platform_import catalog card on the same game so they unlock that card instead of duplicating it,
    # while always keeping honest connector_reported provenance when unlocked via connector.
    for conn_item in deferred_connectors:
        gid = int(conn_item["game_id"])
        raw_key = str(conn_item.get("key") or "").strip().casefold()
        norm_k = re.sub(r"[^a-z0-9]+", "", raw_key) if raw_key else ""
        norm_title = normalize_achievement_title(str(conn_item.get("title") or ""))
        target_idx: int | None = None
        if raw_key and (gid, raw_key) in index_by_ach_key:
            target_idx = index_by_ach_key[(gid, raw_key)]
        elif norm_k and (gid, norm_k) in index_by_norm_ach_key:
            target_idx = index_by_norm_ach_key[(gid, norm_k)]
        elif norm_title and (gid, norm_title) in index_by_key:
            target_idx = index_by_key[(gid, norm_title)][0]
        if target_idx is not None:
            groups[target_idx].append(conn_item)
        else:
            groups.append([conn_item])

    merged: list[dict[str, Any]] = []
    for grp in groups:
        if len(grp) == 1:
            one = grp[0]
            plat = (str(one.get("platform") or "").strip().lower()) or None
            one["platforms"] = [plat] if plat else []
            one["unlocked_platforms"] = [plat] if (plat and one["unlocked"]) else []
            _apply_effective_grade(one)
            merged.append(one)
            continue

        # Prefer platform_import metadata (real title/icon/grade/platform tags), while keeping
        # honest unlock provenance if unlocked only via game_connector.
        pi_rows = [x for x in grp if str(x.get("source") or "") == "platform_import"]
        primary = dict(min(pi_rows or grp, key=_pick_primary_rank))
        plats = sort_platforms(
            [
                str(x.get("platform"))
                for x in (pi_rows or grp)
                if x.get("platform") and str(x.get("platform")).strip() and str(x.get("platform")).strip().lower() != "local"
            ]
        )
        unlocked_rows = [x for x in grp if x["unlocked"]]
        unlocked_pi = [x for x in unlocked_rows if str(x.get("source") or "") == "platform_import"]
        unlocked_plats = sort_platforms(
            [
                str(x.get("platform"))
                for x in unlocked_pi
                if x.get("platform") and str(x.get("platform")).strip() and str(x.get("platform")).strip().lower() != "local"
            ]
        )
        primary["platforms"] = plats
        primary["unlocked_platforms"] = unlocked_plats
        primary["unlocked"] = bool(unlocked_rows)

        if unlocked_rows:
            # Prefer verified platform_import unlock over connector/self_reported when both exist.
            verified_pi = [x for x in unlocked_pi if x.get("verification_level") != "self_reported"]
            pool = verified_pi or unlocked_rows
            dated = [x for x in pool if x.get("unlocked_at")]
            earliest = min(dated, key=lambda x: str(x["unlocked_at"])) if dated else pool[0]
            primary["unlocked_at"] = earliest.get("unlocked_at")
            primary["verification_level"] = earliest.get("verification_level") or primary.get(
                "verification_level"
            )
            primary["origin"] = earliest.get("origin") or primary.get("origin")
            if earliest.get("source") == "game_connector":
                primary["source"] = "game_connector"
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

        _apply_effective_grade(primary)

        # Best numeric progress across linked platforms
        prog_targets = [
            float(x["progress_target"])
            for x in grp
            if x.get("progress_target") is not None and float(x["progress_target"]) > 0
        ]
        if prog_targets:
            best_target = max(prog_targets)
            prog_curs = [
                float(x["progress_current"])
                for x in grp
                if x.get("progress_current") is not None
            ]
            primary["progress_target"] = best_target
            primary["progress_current"] = (
                best_target if primary["unlocked"] else min(best_target, max(prog_curs) if prog_curs else 0.0)
            )
            units = [str(x["progress_unit"]) for x in grp if x.get("progress_unit")]
            if units and not primary.get("progress_unit"):
                primary["progress_unit"] = units[0]

        # Best non-empty description
        descs = [str(x["description"]).strip() for x in grp if x.get("description") and str(x["description"]).strip()]
        if descs and not primary.get("description"):
            primary["description"] = max(descs, key=len)

        # Best non-empty "how_to_earn" guide (prefer player's manual note, otherwise longest fetched guide)
        guides_user = [
            (str(x["how_to_earn"]).strip(), str(x.get("how_to_earn_source") or "user"))
            for x in grp
            if x.get("how_to_earn")
            and str(x["how_to_earn"]).strip()
            and str(x.get("how_to_earn_source") or "").lower() == "user"
        ]
        guides_any = [
            (str(x["how_to_earn"]).strip(), str(x.get("how_to_earn_source") or ""))
            for x in grp
            if x.get("how_to_earn") and str(x["how_to_earn"]).strip()
        ]
        if guides_user:
            best_g, best_src = max(guides_user, key=lambda pair: len(pair[0]))
            primary["how_to_earn"] = best_g
            primary["how_to_earn_source"] = best_src
        elif guides_any and not primary.get("how_to_earn"):
            best_g, best_src = max(guides_any, key=lambda pair: len(pair[0]))
            primary["how_to_earn"] = best_g
            primary["how_to_earn_source"] = best_src or None

        # Best locally cached icon: keep the primary platform's own artwork (e.g. PSN trophy icon)
        # even when locked (CSS dims/grayscales locked icons) instead of overriding it with another
        # platform's icon_locked_path.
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

        # Inherit official DLC / Chapter group metadata (e.g. from PSN onto unified PSN+Steam cards)
        grp_rows = [x for x in grp if x.get("group_id")]
        if grp_rows and not primary.get("group_id"):
            # Prefer PSN row's group metadata
            psn_grp = next((x for x in grp_rows if str(x.get("platform") or "").lower() == "psn"), grp_rows[0])
            primary["group_id"] = psn_grp.get("group_id")
            primary["group_name"] = psn_grp.get("group_name")
            primary["is_dlc"] = bool(psn_grp.get("is_dlc"))
        elif "is_dlc" in primary:
            primary["is_dlc"] = bool(primary.get("is_dlc"))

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
        if "pinned" in primary:
            primary["pinned"] = any(bool(x.get("pinned")) for x in grp)
            pat = [str(x["pinned_at"]) for x in grp if x.get("pinned_at")]
            primary["pinned_at"] = max(pat) if pat else None
        if "hunting" in primary:
            primary["hunting"] = any(bool(x.get("hunting")) for x in grp)
            hat = [str(x["hunting_at"]) for x in grp if x.get("hunting_at")]
            primary["hunting_at"] = max(hat) if hat else None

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
               a.how_to_earn, a.how_to_earn_source,
               a.progress_current, a.progress_target, a.progress_unit,
               a.group_id, a.group_name, a.is_dlc,
               a.source, a.platform, a.grade, a.rarity_percent, a.icon_path, a.icon_locked_path,
               a.is_hidden, a.missable, a.hint_tags, a.pinned, a.pinned_at,
               a.hunting, a.hunting_at,
               u.unlocked_at, u.verification_level, u.origin
        FROM achievements a
        LEFT JOIN achievement_unlocks u ON u.achievement_id = a.id
        {where}
        ORDER BY a.game_id, a.id
        """,
        params,
    ).fetchall()
    return deduplicate_catalog_rows([dict(r) for r in rows])
