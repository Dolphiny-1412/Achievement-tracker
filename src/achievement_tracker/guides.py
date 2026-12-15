"""Achievement walkthrough / "How to earn" lookup and local storage.

Provides:
- Pure HTML parser for structured trophy-guide tables (e.g. PowerPyx WordPress
  REST API posts) that extracts concise plain-text "How to earn" summaries.
- Safe, explicit on-demand lookup against PowerPyx's public WordPress JSON API
  (HTTPS only, strict host allowlist, sequel-number matching guard, never
  called automatically in the background).
- Local persistence on ``achievements.how_to_earn`` / ``how_to_earn_source``
  so guides work completely offline once fetched or edited by the player.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urlsplit

from .adapters import AdapterError, HttpFetcher, UrllibFetcher
from .db import transaction
from .dedup import normalize_achievement_title
from .hints import UnknownAchievementError

POWERPYX_HOSTS = frozenset({"www.powerpyx.com", "powerpyx.com"})
_WP_POSTS_URL = "https://www.powerpyx.com/wp-json/wp/v2/posts"

MAX_HOW_TO_EARN_CHARS = 600
_GUIDE_SUMMARY_CHARS = 380

_TRADEMARK_RE = re.compile(r"[™®©]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_EDITION_NOISE_RE = re.compile(
    r"\b(?:remastered|definitive|complete|goty|game of the year|edition|"
    r"director'?s? cut|hd|anniversary|enhanced|deluxe|ultimate|collector'?s?)\b",
    re.I,
)
_SEQUEL_NUM_RE = re.compile(r"\b(\d{1,2}|ii|iii|iv|vi|vii|viii|ix|x)\b", re.I)
_ROMAN_TO_ARABIC = {
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "x": "10",
}

_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S | re.I)
_COLSPAN_RE = re.compile(r"colspan\s*=\s*[\"']?[2-5][\"']?", re.I)
_STRIP_EMBED_RE = re.compile(r"<(iframe|script|style|noscript)\b[^>]*>.*?</\1>", re.S | re.I)
_BLOCK_BREAK_RE = re.compile(r"</?(?:p|div|li|br|ul|ol|h[1-6]|blockquote)\b[^>]*>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class GuideFetchResult:
    guide_title: str
    guide_slug: str
    source_label: str
    entries: dict[str, str]  # raw trophy title -> concise how-to-earn text


@dataclass(frozen=True)
class GuideSyncSummary:
    game_id: int
    game_name: str
    matched: int
    total_parsed: int
    guide_title: str | None
    source_label: str | None


def _clean_game_title(name: str) -> str:
    s = _TRADEMARK_RE.sub("", name or "")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return _SPACE_RE.sub(" ", s).strip()


def _slugify(name: str) -> str:
    cleaned = _clean_game_title(name).lower().replace("'", "").replace("\u2019", "")
    return _NON_ALNUM_RE.sub("-", cleaned).strip("-")


def _title_tokens(name: str) -> set[str]:
    cleaned = _clean_game_title(name).lower().replace("'", "").replace("\u2019", "")
    cleaned = _EDITION_NOISE_RE.sub(" ", cleaned)
    return {t for t in _NON_ALNUM_RE.split(cleaned) if t and t not in {"the", "a", "an", "of", "and"}}


def _sequel_numbers(name: str) -> set[str]:
    out: set[str] = set()
    for m in _SEQUEL_NUM_RE.findall(_clean_game_title(name).lower()):
        out.add(_ROMAN_TO_ARABIC.get(m, m))
    return out


def _strip_guide_suffix(post_title: str) -> str:
    t = html.unescape(post_title or "")
    t = re.sub(r"\s*trophy\s+guide.*$", "", t, flags=re.I)
    t = re.sub(r"\s*achievement\s+guide.*$", "", t, flags=re.I)
    return t.strip(" -–—:|")


def _guide_title_matches_game(game_name: str, post_title: str) -> bool:
    if "trophy guide" not in post_title.lower() and "achievement guide" not in post_title.lower():
        return False
    base_post = _strip_guide_suffix(post_title)
    if not base_post:
        return False
    # Sequel-number guard so "Spider-Man 2" never matches "Spider-Man" (or vice-versa)
    g_nums = _sequel_numbers(game_name)
    p_nums = _sequel_numbers(base_post)
    if g_nums != p_nums:
        return False
    p_toks = _title_tokens(base_post)
    if not p_toks:
        return False
    # Check both full game title and pre-colon main title (e.g. "Resident Evil 7: Biohazard" -> "Resident Evil 7")
    candidates = [game_name]
    if ":" in game_name:
        main_part = game_name.split(":", 1)[0].strip()
        if len(main_part) >= 4:
            candidates.append(main_part)
    for cand in candidates:
        g_toks = _title_tokens(cand)
        if not g_toks:
            continue
        if g_toks == p_toks:
            return True
        overlap = len(g_toks & p_toks)
        if (overlap / len(g_toks) >= 0.8) and (overlap / len(p_toks) >= 0.7):
            return True
    return False


def _trim_summary(text: str, max_chars: int = _GUIDE_SUMMARY_CHARS) -> str:
    clean = _SPACE_RE.sub(" ", text).strip()
    if len(clean) <= max_chars:
        return clean
    cut = clean[:max_chars]
    for sep in (". ", "! ", "? "):
        idx = cut.rfind(sep)
        if idx >= int(max_chars * 0.4):
            return cut[: idx + 1].strip()
    return cut.rstrip(" ,;:-") + "…"


def _clean_guide_fragment(frag: str) -> str:
    desc_html = _STRIP_EMBED_RE.sub(" ", frag)
    desc_html = _BLOCK_BREAK_RE.sub("\n", desc_html)
    raw_lines = [
        _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", ln))).strip()
        for ln in desc_html.splitlines()
    ]
    good_lines = [
        ln
        for ln in raw_lines
        if ln
        and not ln.startswith("»")
        and not ln.lower().startswith("related")
        and not ln.lower().startswith("advertisement")
        and not ln.lower().startswith("my character level")
        and not ln.lower().startswith("my weapon for")
        and not re.match(r"^https?://\S+$", ln)
    ]
    if not good_lines:
        return ""
    joined = re.sub(r"https?://\S+", "", " ".join(good_lines))
    return _trim_summary(joined)


def parse_trophy_guide_html(html_text: str) -> dict[str, str]:
    """Extract ``{trophy_title: how_to_earn_summary}`` from a trophy guide HTML body."""
    if not html_text:
        return {}
    entries: dict[str, str] = {}
    trs = _TR_RE.findall(html_text)
    for i in range(len(trs) - 1):
        body_row = trs[i + 1]
        if not _COLSPAN_RE.search(body_row):
            continue
        tds = _TD_RE.findall(trs[i])
        if len(tds) < 2:
            continue
        title_cell = re.sub(r"<br\s*/?>", "\n", tds[1], flags=re.I)
        title_cell = html.unescape(_TAG_RE.sub("", title_cell)).strip()
        title_lines = [ln.strip() for ln in title_cell.splitlines() if ln.strip()]
        if not title_lines:
            continue
        title = _SPACE_RE.sub(" ", title_lines[0]).strip()
        if not title or len(title) > 160:
            continue

        m_td = _TD_RE.search(body_row)
        desc_html = m_td.group(1) if m_td else body_row
        summary = _clean_guide_fragment(desc_html)
        if summary and title not in entries:
            entries[title] = summary

    # Fallback for older guides (e.g. 2015 Bloodborne) that use <a name="slug"> or <a id="slug">
    # section anchors instead of trophy tables.
    if not entries:
        anchors = list(re.finditer(r'<a\b[^>]*\b(?:name|id)\s*=\s*["\']([a-z0-9_-]{3,80})["\'][^>]*>', html_text, re.I))
        for idx, m in enumerate(anchors):
            raw_slug = m.group(1)
            if raw_slug.lower() in {"top", "toc", "roadmap", "intro", "introduction", "comments"}:
                continue
            start = m.end()
            end = anchors[idx + 1].start() if idx + 1 < len(anchors) else min(len(html_text), start + 2500)
            chunk = html_text[start : min(end, start + 2500)]
            summary = _clean_guide_fragment(chunk)
            title = raw_slug.replace("_", " ").replace("-", " ").strip()
            if title and summary and len(summary) >= 24 and title not in entries:
                entries[title] = summary
    return entries


def _roman_to_arabic_slug(slug: str) -> str:
    return "-".join(_ROMAN_TO_ARABIC.get(tok, tok) for tok in slug.split("-"))


def _slug_candidates(game_name: str) -> list[str]:
    clean = _clean_game_title(game_name)
    roots_raw = [
        _slugify(clean),
        _slugify(_EDITION_NOISE_RE.sub(" ", clean)),
    ]
    if ":" in clean:
        main_part = clean.split(":", 1)[0].strip()
        if len(main_part) >= 4:
            roots_raw.append(_slugify(main_part))
    roots: list[str] = []
    for r in roots_raw:
        if r:
            roots.append(r)
            arab = _roman_to_arabic_slug(r)
            if arab != r:
                roots.append(arab)
    cands: list[str] = []
    for root in dict.fromkeys(roots):
        cands.append(f"{root}-trophy-guide-roadmap")
        cands.append(f"{root}-trophy-guide")
    return cands


def _wp_get_json(url: str, fetcher: HttpFetcher) -> list[dict]:
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in POWERPYX_HOSTS:
        raise AdapterError(f"refusing request to disallowed URL host: {parts.hostname!r}")
    resp = fetcher.get(url, timeout=15.0)
    if resp.status != 200:
        return []
    try:
        parsed = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []


def fetch_powerpyx_trophy_guide(
    game_name: str,
    *,
    fetcher: HttpFetcher | None = None,
) -> GuideFetchResult | None:
    """Look up a game's trophy guide via PowerPyx's public WordPress REST API."""
    clean_name = _clean_game_title(game_name)
    if not clean_name:
        return None
    http = fetcher or UrllibFetcher(allowed_hosts=POWERPYX_HOSTS)

    post: dict | None = None
    # Step 1: fast exact slug lookup (<game>-trophy-guide-roadmap)
    for slug in _slug_candidates(clean_name):
        url = f"{_WP_POSTS_URL}?slug={quote(slug)}&_fields=id,slug,title,content"
        try:
            docs = _wp_get_json(url, http)
        except AdapterError:
            continue
        if docs and isinstance(docs[0], dict):
            rendered_title = str((docs[0].get("title") or {}).get("rendered") or "")
            if _guide_title_matches_game(clean_name, rendered_title):
                post = docs[0]
                break

    # Step 2: WordPress relevance search fallback
    if post is None:
        q = urlencode(
            {
                "search": f"{clean_name} Trophy Guide Roadmap",
                "orderby": "relevance",
                "per_page": "6",
                "_fields": "id,slug,title,content",
            }
        )
        try:
            docs = _wp_get_json(f"{_WP_POSTS_URL}?{q}", http)
        except AdapterError:
            docs = []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            rendered_title = str((doc.get("title") or {}).get("rendered") or "")
            if _guide_title_matches_game(clean_name, rendered_title):
                post = doc
                break

    if post is None:
        return None

    content_html = str((post.get("content") or {}).get("rendered") or "")
    entries = parse_trophy_guide_html(content_html)
    if not entries:
        return None
    return GuideFetchResult(
        guide_title=html.unescape(str((post.get("title") or {}).get("rendered") or "")).strip(),
        guide_slug=str(post.get("slug") or ""),
        source_label="PowerPyx Trophy Guide",
        entries=entries,
    )


def sync_how_to_earn_for_game(
    conn: sqlite3.Connection,
    game_id: int,
    *,
    fetcher: HttpFetcher | None = None,
) -> GuideSyncSummary:
    """Fetch and cache 'How to earn' guide summaries for all matching achievements of ``game_id``."""
    grow = conn.execute("SELECT id, name FROM games WHERE id = ?", (game_id,)).fetchone()
    if grow is None:
        raise ValueError(f"no game with id {game_id}")
    game_name = str(grow["name"])

    result = fetch_powerpyx_trophy_guide(game_name, fetcher=fetcher)
    if result is None:
        return GuideSyncSummary(
            game_id=game_id,
            game_name=game_name,
            matched=0,
            total_parsed=0,
            guide_title=None,
            source_label=None,
        )

    # Index parsed entries by normalized title for resilient cross-platform matching
    by_norm: dict[str, str] = {}
    for raw_title, summary in result.entries.items():
        norm = normalize_achievement_title(raw_title)
        if norm and norm not in by_norm:
            by_norm[norm] = summary

    ach_rows = conn.execute(
        "SELECT id, title, how_to_earn_source FROM achievements WHERE game_id = ?",
        (game_id,),
    ).fetchall()

    matched_titles: set[str] = set()
    updates: list[tuple[str, str, int]] = []
    for row in ach_rows:
        # Never overwrite a player's own manual note!
        if str(row["how_to_earn_source"] or "").lower() == "user":
            continue
        norm = normalize_achievement_title(str(row["title"] or ""))
        if not norm:
            continue
        guide_text = by_norm.get(norm)
        if guide_text:
            updates.append((guide_text, result.source_label, int(row["id"])))
            matched_titles.add(norm)

    if updates:
        with transaction(conn):
            conn.executemany(
                "UPDATE achievements SET how_to_earn = ?, how_to_earn_source = ? WHERE id = ?",
                updates,
            )

    return GuideSyncSummary(
        game_id=game_id,
        game_name=game_name,
        matched=len(matched_titles),
        total_parsed=len(result.entries),
        guide_title=result.guide_title,
        source_label=result.source_label,
    )


def set_achievement_how_to_earn(
    conn: sqlite3.Connection,
    achievement_id: int,
    text: str | None,
    *,
    source: str = "user",
) -> str | None:
    """Save or clear a custom 'How to earn' explanation on an achievement (and its matching cross-platform siblings)."""
    row = conn.execute(
        "SELECT id, game_id, title FROM achievements WHERE id = ?",
        (achievement_id,),
    ).fetchone()
    if row is None:
        raise UnknownAchievementError(f"no achievement with id {achievement_id}")

    cleaned: str | None
    if text is None or not text.strip():
        cleaned = None
        src_val = None
    else:
        cleaned = _SPACE_RE.sub(" ", text).strip()
        if len(cleaned) > MAX_HOW_TO_EARN_CHARS:
            raise ValueError(f"how_to_earn must be {MAX_HOW_TO_EARN_CHARS} characters or fewer")
        src_val = (source or "user").strip() or "user"

    # Update the achievement AND any cross-platform sibling row with the same normalized title on the same game
    target_ids = [int(row["id"])]
    if row["game_id"] is not None:
        norm = normalize_achievement_title(str(row["title"] or ""))
        if norm:
            for sib in conn.execute(
                "SELECT id, title FROM achievements WHERE game_id = ? AND id != ?",
                (row["game_id"], row["id"]),
            ):
                if normalize_achievement_title(str(sib["title"] or "")) == norm:
                    target_ids.append(int(sib["id"]))

    with transaction(conn):
        conn.executemany(
            "UPDATE achievements SET how_to_earn = ?, how_to_earn_source = ? WHERE id = ?",
            [(cleaned, src_val, tid) for tid in target_ids],
        )
    return cleaned
