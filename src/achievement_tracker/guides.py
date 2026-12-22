"""Achievement walkthrough, missable-flag detection, and uploader attribution.

Provides:
- Pure HTML parsers for:
  1. Structured trophy-guide tables (PowerPyx WordPress REST API posts), and
  2. Steam Community Achievement Guides (``steamcommunity.com/app/<appid>/guides``
     and ``steamcommunity.com/sharedfiles/filedetails/?id=<id>``), including
     exact guide uploader attribution, roadmap & section missable detection,
     and resilient matching across sections, tables, headings, bold/underlined
     anchors, lists, and plain-line walkthroughs.
- Safe, explicit on-demand lookup (HTTPS only, strict host allowlist,
  sequel-number matching guard, polite HTTP 429 backoff + honest rate-limit
  reporting, never called automatically in the background).
- Local persistence on ``achievements.how_to_earn``,
  ``achievements.how_to_earn_source`` (crediting the guide uploader), and
  ``achievements.missable`` so everything works offline once cached.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence
from urllib.parse import quote, urlencode, urlsplit

from .adapters import AdapterError, HttpFetcher, UrllibFetcher
from .db import transaction
from .dedup import normalize_achievement_title
from .hints import UnknownAchievementError

POWERPYX_HOSTS = frozenset({"www.powerpyx.com", "powerpyx.com"})
STEAM_COMMUNITY_HOSTS = frozenset({"steamcommunity.com"})
GUIDE_ALLOWED_HOSTS = POWERPYX_HOSTS | STEAM_COMMUNITY_HOSTS

_WP_POSTS_URL = "https://www.powerpyx.com/wp-json/wp/v2/posts"
_STEAM_GUIDES_URL = "https://steamcommunity.com/app/{appid}/guides/"
_STEAM_GUIDE_DETAIL_URL = "https://steamcommunity.com/sharedfiles/filedetails/?id={fid}"

# Includes mature-content preference cookies so M-rated Steam games (e.g. Papers Please,
# Outlast 2, etc.) return their public community guides instead of empty age-gate pages.
_STEAM_COMMUNITY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "wants_mature_content=1; birthtime=631152001; lastagecheckage=1-0-1990",
}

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

# Steam Community HTML patterns
_STEAM_GUIDE_ITEM_RE = re.compile(
    r'(?:data-publishedfileid="(\d+)"|filedetails/\?id=(\d+)).*?<div class="workshopItemTitle[^"]*">(.*?)</div>',
    re.S | re.I,
)
_STEAM_GUIDE_TITLE_RE = re.compile(r'<div class="workshopItemTitle[^"]*">(.*?)</div>', re.S | re.I)
_STEAM_GUIDE_AUTHOR_RE = re.compile(r'<div class="friendBlockContent">\s*([^<\r\n]+)', re.I)
_STEAM_SUBSECTION_RE = re.compile(
    r'<div class="subSectionTitle">(.*?)</div>.*?<div class="subSectionDesc">(.*?)</div>\s*</div>',
    re.S | re.I,
)
_STEAM_BB_ROW_RE = re.compile(
    r'<div class="bb_table_tr">(.*?)</div>\s*(?=<div class="bb_table_tr">|<div style="clear|</div>)',
    re.S | re.I,
)
_STEAM_BB_CELL_RE = re.compile(r'<div class="bb_table_(?:td|th)">(.*?)</div>', re.S | re.I)
_STEAM_ANCHOR_TAG_RE = re.compile(
    r'<div class="bb_h[123]"[^>]*>(.*?)</div>'
    r"|<h[1-6]\b[^>]*>(.*?)</h[1-6]>"
    r"|<(?:b|strong|u)\b[^>]*>(.*?)</(?:b|strong|u)>",
    re.S | re.I,
)
_STEAM_KEY_APPID_RE = re.compile(r"^steam[_:](\d+)[_:]", re.I)
_LEADING_DECOR_RE = re.compile(r'^[\s\u2022\u25cf\u25aa\u25b8\u2605\u2606\-\*•●▪▸★☆🏆🔒⚠️"\'“”‘’]+')
_TRAILING_DECOR_RE = re.compile(r'[\s"\'“”‘’]+$')
_PREFIX_LABEL_RE = re.compile(
    r"^(?:(?:hidden|secret|missable|achievement|trophy)\s*[:\-]\s*)+",
    re.I,
)
_ROADMAP_MISSABLE_LINE_RE = re.compile(
    r"(?:missable\s+(?:achievements?|trophies|list)|missables?)\s*[:\-]\s*(.+)",
    re.I,
)

# Missable detection (negations stripped before checking positive markers)
_MISSABLE_NEGATION_RE = re.compile(
    r"\b(?:non[-\s]?missable|unmissable|not\s+(?:a\s+)?missable|"
    r"(?:can(?:'t|not)|won'?t)\s+be\s+missed|"
    r"(?:no|zero|0|none(?:\s+are)?|aren'?t|are\s+not)\s+missable|"
    r"missable\s*[:\-]\s*(?:no|none|0|false))\b",
    re.I,
)
_MISSABLE_POS_RE = re.compile(
    r"(?:[\[\(]\s*(?:highly\s+|potentially\s+|very\s+|easily\s+)?missable\b"
    r"|\bmissable\s*[:\-]\s*(?:yes|true)\b"
    r"|\b(?:highly|easily|potentially|very)\s+missable\b"
    r"|\b(?:this|the)\s+(?:achievement|trophy)\s+is\s+(?:highly\s+|potentially\s+|very\s+)?missable\b"
    r"|\b(?:can|could|may)\s+(?:easily\s+)?be\s+missed\b"
    r"|\bmissable\s*[!])",
    re.I,
)


class GuideRateLimitError(AdapterError):
    """Raised when Steam Community temporarily rate-limits guide detail fetches (HTTP 429)."""


@dataclass(frozen=True)
class GuideFetchResult:
    guide_title: str
    guide_slug: str
    source_label: str
    entries: dict[str, str]  # raw trophy/achievement title -> concise how-to-earn text
    missable_titles: frozenset[str] = frozenset()  # normalized achievement titles marked missable
    guide_author: str | None = None


@dataclass(frozen=True)
class GuideSyncSummary:
    game_id: int
    game_name: str
    matched: int
    total_parsed: int
    guide_title: str | None
    source_label: str | None
    missable_marked: int = 0
    guide_author: str | None = None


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


def _section_title_is_missable(section_title: str) -> bool:
    """Return True if a guide section heading explicitly groups missable achievements."""
    clean = _SPACE_RE.sub(" ", section_title or "").strip()
    if not clean or "missable" not in clean.lower():
        return False
    if _MISSABLE_NEGATION_RE.search(clean):
        return False
    return True


def _text_indicates_missable(text: str) -> bool:
    """Return True if an achievement's guide text explicitly marks it as missable."""
    if not text or "miss" not in text.lower():
        return False
    scrubbed = _MISSABLE_NEGATION_RE.sub(" ", text)
    if _MISSABLE_POS_RE.search(scrubbed):
        return True
    prefix = scrubbed.strip()[:56]
    if re.match(r"^(?:⚠️\s*)?missable\b", prefix, re.I):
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


def parse_trophy_guide_details(html_text: str) -> tuple[dict[str, str], set[str]]:
    """Extract ``({trophy_title: how_to_earn}, {normalized_missable_titles})`` from a PowerPyx guide."""
    if not html_text:
        return {}, set()
    entries: dict[str, str] = {}
    missables: set[str] = set()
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
        raw_first = _SPACE_RE.sub(" ", title_lines[0]).strip()
        header_missable = _text_indicates_missable(title_cell)
        title = re.sub(r"\s*[\[\(][^\]\)]*missable[^\]\)]*[\]\)]\s*", " ", raw_first, flags=re.I).strip()
        if not title or len(title) > 160:
            continue

        m_td = _TD_RE.search(body_row)
        desc_html = m_td.group(1) if m_td else body_row
        summary = _clean_guide_fragment(desc_html)
        if summary and title not in entries:
            entries[title] = summary
            if header_missable or _text_indicates_missable(summary):
                norm = normalize_achievement_title(title)
                if norm:
                    missables.add(norm)

    if not entries:
        anchors = list(
            re.finditer(r'<a\b[^>]*\b(?:name|id)\s*=\s*["\']([a-z0-9_-]{3,80})["\'][^>]*>', html_text, re.I)
        )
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
                if _text_indicates_missable(summary):
                    norm = normalize_achievement_title(title)
                    if norm:
                        missables.add(norm)
    return entries, missables


def parse_trophy_guide_html(html_text: str) -> dict[str, str]:
    """Extract ``{trophy_title: how_to_earn_summary}`` from a trophy guide HTML body."""
    entries, _ = parse_trophy_guide_details(html_text)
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
    entries, missables = parse_trophy_guide_details(content_html)
    if not entries:
        return None
    return GuideFetchResult(
        guide_title=html.unescape(str((post.get("title") or {}).get("rendered") or "")).strip(),
        guide_slug=str(post.get("slug") or ""),
        source_label="PowerPyx Trophy Guide",
        entries=entries,
        missable_titles=frozenset(missables),
        guide_author="PowerPyx",
    )


# -- Steam Community Achievement Guides ---------------------------------------


def _rank_steam_guide_candidate(title: str) -> int:
    low = (title or "").lower()
    score = 0
    if "100%" in low or "100 %" in low:
        score += 35
    if (
        "all achievement" in low
        or "achievement guide" in low
        or "achievements guide" in low
        or "achievementsguide" in low
        or "achievement walkthrough" in low
    ):
        score += 32
    if "trophy guide" in low or "platinum" in low:
        score += 24
    if "achievement" in low or "acheivement" in low or "conquista" in low or "logro" in low:
        score += 14
    if "complete" in low or "full guide" in low or "walkthrough" in low or "roadmap" in low:
        score += 10
    if "missable" in low:
        score += 10
    # Deprioritize non-English or single-topic / joke / non-achievement-list guides
    if any(ord(ch) > 0x024F for ch in title or ""):
        score -= 18
    for penalty_kw, pts in (
        ("speedrun", -22),
        ("interactive map", -28),
        ("tier list", -25),
        ("wallpaper", -30),
        ("console command", -20),
        ("cheat", -20),
        ("save file", -20),
        ("100% save", -25),
        ("clickbait", -30),
        ("not fake", -25),
        ("ending", -6),
    ):
        if penalty_kw in low:
            score += pts
    return score


def parse_steam_guide_list_html(html_text: str) -> list[tuple[str, str]]:
    """Extract and rank ``(publishedfileid, guide_title)`` pairs from a Steam app guides page."""
    if not html_text:
        return []
    seen: set[str] = set()
    raw: list[tuple[int, int, str, str]] = []
    for idx, (fid1, fid2, raw_title) in enumerate(_STEAM_GUIDE_ITEM_RE.findall(html_text)):
        fid = fid1 or fid2
        if not fid or fid in seen:
            continue
        seen.add(fid)
        title = _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub("", raw_title))).strip()
        if not title:
            continue
        raw.append((_rank_steam_guide_candidate(title), -idx, fid, title))
    raw.sort(reverse=True)
    return [(fid, title) for _, _, fid, title in raw]


def extract_steam_guide_credit(html_text: str) -> tuple[str, str]:
    """Return ``(guide_title, author_credit)`` from a Steam Community guide detail page."""
    m_title = _STEAM_GUIDE_TITLE_RE.search(html_text or "")
    guide_title = (
        _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub("", m_title.group(1)))).strip()
        if m_title
        else "Steam Community Achievement Guide"
    )
    authors: list[str] = []
    for raw_author in _STEAM_GUIDE_AUTHOR_RE.findall(html_text or ""):
        clean_a = _SPACE_RE.sub(" ", html.unescape(raw_author)).strip()
        if clean_a and clean_a not in authors:
            authors.append(clean_a)
    if not authors:
        author_credit = "Steam Community Contributor"
    elif len(authors) <= 3:
        author_credit = ", ".join(authors)
    else:
        author_credit = f"{', '.join(authors[:2])} + {len(authors) - 2} co-authors"
    return guide_title, author_credit


def _match_known_title(candidate: str, known_by_norm: dict[str, str], *, allow_short: bool = False) -> str | None:
    """Match a heading/cell/line label from a Steam guide to one of the game's known achievement titles."""
    clean = _SPACE_RE.sub(" ", html.unescape(candidate or "")).strip()
    clean = _LEADING_DECOR_RE.sub("", clean)
    clean = _TRAILING_DECOR_RE.sub("", clean)
    if not clean or len(clean) > 200:
        return None
    variants = [clean]
    no_prefix = _PREFIX_LABEL_RE.sub("", clean).strip()
    if no_prefix and no_prefix != clean:
        variants.append(no_prefix)
    for base in list(variants):
        no_num = re.sub(r"^(?:#?\d{1,3}[\.\)\-:]\s+)", "", base).strip()
        if no_num and no_num != base:
            variants.append(no_num)
    for base in list(variants):
        no_tag = re.sub(r"\s*[\[\(][^\]\)]{1,45}[\]\)]\s*$", "", base).strip()
        if no_tag and no_tag != base:
            variants.append(no_tag)
        for sep in (" — ", " – ", " - ", ": ", " | "):
            if sep in base:
                left = base.split(sep, 1)[0].strip()
                if left:
                    variants.append(left)
    for v in variants:
        v2 = _TRAILING_DECOR_RE.sub("", _LEADING_DECOR_RE.sub("", v)).strip()
        norm = normalize_achievement_title(v2)
        if not norm:
            continue
        if not allow_short and len(norm) < 3:
            continue
        if norm in known_by_norm:
            return known_by_norm[norm]
    return None


def _scan_roadmap_missables(sec_html: str, known_by_norm: dict[str, str]) -> set[str]:
    """Scan roadmap/overview lines like 'Missable achievements: A, B, C' for known achievement titles."""
    found: set[str] = set()
    plain = _BLOCK_BREAK_RE.sub("\n", _STRIP_EMBED_RE.sub(" ", sec_html))
    lines = [_SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", ln))).strip() for ln in plain.splitlines()]
    for ln in lines:
        if not ln or "missable" not in ln.lower():
            continue
        if _MISSABLE_NEGATION_RE.search(ln):
            continue
        m = _ROADMAP_MISSABLE_LINE_RE.search(ln)
        if not m:
            continue
        tail = m.group(1)
        if _MISSABLE_NEGATION_RE.search(tail):
            continue
        norm_tail = f" {normalize_achievement_title(tail)} "
        for norm_t in known_by_norm:
            if len(norm_t) >= 4 and f" {norm_t} " in norm_tail:
                found.add(norm_t)
    return found


def parse_steam_guide_html(
    html_text: str,
    known_titles: Sequence[str],
) -> tuple[dict[str, str], set[str]]:
    """Extract ``({canonical_title: how_to_earn}, {normalized_missable_titles})`` from a Steam guide page."""
    if not html_text or not known_titles:
        return {}, set()

    known_by_norm: dict[str, str] = {}
    for t in known_titles:
        norm = normalize_achievement_title(t)
        if norm and norm not in known_by_norm:
            known_by_norm[norm] = t
    if not known_by_norm:
        return {}, set()

    sections: list[tuple[str, str]] = []
    for raw_st, raw_sd in _STEAM_SUBSECTION_RE.findall(html_text):
        st = _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", raw_st))).strip()
        sections.append((st, raw_sd))
    if not sections:
        sections = [("", html_text)]

    entries: dict[str, str] = {}
    missables: set[str] = set()

    def _record(title: str, summary: str, is_missable: bool) -> None:
        norm = normalize_achievement_title(title)
        if not norm:
            return
        if is_missable:
            missables.add(norm)
        clean_s = _trim_summary(summary)
        if len(clean_s) < 6:
            return
        prev = entries.get(title)
        if prev is None or len(clean_s) > len(prev) + 20:
            entries[title] = clean_s

    for sec_title, sec_html in sections:
        sec_missable = _section_title_is_missable(sec_title)
        missables.update(_scan_roadmap_missables(sec_html, known_by_norm))

        # Strategy A: The section title itself is an achievement title
        matched_sec = _match_known_title(sec_title, known_by_norm, allow_short=True)
        if matched_sec:
            summary = _clean_guide_fragment(sec_html)
            if summary:
                _record(
                    matched_sec,
                    summary,
                    sec_missable or _text_indicates_missable(sec_title) or _text_indicates_missable(summary),
                )
            continue

        section_matches_before = len(entries)

        # Strategy B: Steam BBCode tables (<div class="bb_table_tr">)
        for row_html in _STEAM_BB_ROW_RE.findall(sec_html):
            cells = _STEAM_BB_CELL_RE.findall(row_html)
            if len(cells) < 2:
                continue
            cell_texts = [_clean_guide_fragment(c) for c in cells]
            matched_idx: int | None = None
            matched_title: str | None = None
            for ci, ct in enumerate(cell_texts):
                raw_lines = [
                    _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", ln))).strip()
                    for ln in re.sub(r"<br\s*/?>", "\n", cells[ci], flags=re.I).splitlines()
                    if _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", ln))).strip()
                ]
                for probe in (raw_lines[:2] if raw_lines else []) + [ct]:
                    hit = _match_known_title(probe, known_by_norm)
                    if hit:
                        matched_idx = ci
                        matched_title = hit
                        break
                if matched_title:
                    break
            if matched_title is None or matched_idx is None:
                continue
            other_cells = [ct for ci, ct in enumerate(cell_texts) if ci != matched_idx and ct]
            body_text = " — ".join(other_cells) if other_cells else ""
            row_full = " ".join(c for c in cell_texts if c)
            if body_text:
                _record(
                    matched_title,
                    body_text,
                    sec_missable or _text_indicates_missable(row_full),
                )

        # Strategy C: BBCode headings (<div class="bb_h1|2|3">), <h*>, and <b>/<strong>/<u> anchors
        hits: list[tuple[int, int, str, str, bool]] = []
        for m in _STEAM_ANCHOR_TAG_RE.finditer(sec_html):
            inner = m.group(1) or m.group(2) or m.group(3) or ""
            is_heading = m.group(1) is not None or m.group(2) is not None
            label = _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", inner))).strip()
            matched = _match_known_title(label, known_by_norm, allow_short=is_heading)
            if matched:
                hits.append((m.start(), m.end(), matched, label, is_heading))
            elif is_heading and hits:
                hits.append((m.start(), m.end(), "", label, True))

        for i, (_st_pos, end_pos, matched_title, raw_label, _is_h) in enumerate(hits):
            if not matched_title:
                continue
            next_start = hits[i + 1][0] if i + 1 < len(hits) else len(sec_html)
            chunk = sec_html[end_pos : min(next_start, end_pos + 2500)]
            summary = _clean_guide_fragment(chunk)
            if not summary:
                for sep in (" — ", " – ", " - ", ": "):
                    if sep in raw_label:
                        tail = raw_label.split(sep, 1)[1].strip()
                        if len(tail) >= 12:
                            summary = _trim_summary(tail)
                            break
            if summary:
                _record(
                    matched_title,
                    summary,
                    sec_missable or _text_indicates_missable(raw_label) or _text_indicates_missable(summary),
                )

        # Strategy D: Plain-line / <li> fallback for any achievements not matched by tables/headings/bold
        plain = _BLOCK_BREAK_RE.sub("\n", _STRIP_EMBED_RE.sub(" ", sec_html))
        lines = [
            _SPACE_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", ln))).strip()
            for ln in plain.splitlines()
        ]
        lines = [ln for ln in lines if ln]
        idx = 0
        while idx < len(lines):
            ln = lines[idx]
            matched_t: str | None = None
            inline_body = ""
            for sep in (" — ", " – ", " - ", ": "):
                if sep in ln:
                    left, right = ln.split(sep, 1)
                    hit = _match_known_title(left, known_by_norm)
                    if hit and hit not in entries and len(right.strip()) >= 12:
                        matched_t = hit
                        inline_body = right.strip()
                        break
            if matched_t is not None:
                _record(
                    matched_t,
                    inline_body,
                    sec_missable or _text_indicates_missable(ln),
                )
            else:
                hit = _match_known_title(ln, known_by_norm)
                if hit and hit not in entries and idx + 1 < len(lines):
                    nxt = lines[idx + 1]
                    if _match_known_title(nxt, known_by_norm) is None and len(nxt) >= 12:
                        _record(
                            hit,
                            nxt,
                            sec_missable or _text_indicates_missable(ln) or _text_indicates_missable(nxt),
                        )
                        idx += 1
            idx += 1

    return entries, missables


def _steam_get_html(
    url: str,
    fetcher: HttpFetcher,
    *,
    is_live: bool = False,
) -> tuple[int, str | None]:
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() not in STEAM_COMMUNITY_HOSTS:
        raise AdapterError(f"refusing request to disallowed URL host: {parts.hostname!r}")
    # Polite retry on transient HTTP 429 when fetching live
    waits = (0.0, 2.5, 5.5) if is_live else (0.0,)
    last_status = 0
    for wait_s in waits:
        if wait_s > 0:
            time.sleep(wait_s)
        resp = fetcher.get(url, timeout=15.0)
        last_status = resp.status
        if resp.status == 200:
            return 200, resp.body.decode("utf-8", errors="replace")
        if resp.status != 429:
            return resp.status, None
    return last_status, None


def fetch_steam_community_guide(
    steam_appid: str,
    known_titles: Sequence[str],
    *,
    fetcher: HttpFetcher | None = None,
    max_guides_to_try: int = 2,
    polite_delay: float = 1.25,
) -> GuideFetchResult | None:
    """Search Steam Community Achievement Guides for ``steam_appid`` and credit the uploader."""
    clean_appid = str(steam_appid or "").strip()
    if not clean_appid.isdigit() or not known_titles:
        return None

    is_live = fetcher is None
    use_delay = is_live and polite_delay > 0
    http = fetcher or UrllibFetcher(
        allowed_hosts=STEAM_COMMUNITY_HOSTS,
        extra_headers=_STEAM_COMMUNITY_HEADERS,
    )

    base = _STEAM_GUIDES_URL.format(appid=clean_appid)
    candidates: list[tuple[str, str]] = []
    seen_fids: set[str] = set()
    # Check Achievements+English first, then untagged searchtext=achievement, then general top-rated
    for query in (
        "browsefilter=toprated&browsesort=toprated&requiredtags[]=Achievements&requiredtags[]=English&p=1",
        "browsefilter=toprated&browsesort=toprated&searchtext=achievement&p=1",
        "browsefilter=toprated&browsesort=toprated&p=1",
    ):
        try:
            st, list_html = _steam_get_html(f"{base}?{query}", http, is_live=is_live)
        except AdapterError:
            st, list_html = 0, None
        if st == 200 and list_html:
            found = parse_steam_guide_list_html(list_html)
            for fid, gtitle in found:
                if fid not in seen_fids:
                    seen_fids.add(fid)
                    candidates.append((fid, gtitle))
            # Stop searching once we have a high-scoring achievement guide candidate
            if candidates and _rank_steam_guide_candidate(candidates[0][1]) >= 35:
                break
        if use_delay:
            time.sleep(min(0.8, polite_delay))

    if not candidates:
        return None

    # Re-rank combined candidates so the best 100% Achievement Guide is tried first
    candidates.sort(key=lambda pair: _rank_steam_guide_candidate(pair[1]), reverse=True)

    best_result: GuideFetchResult | None = None
    good_enough = max(4, int(len(known_titles) * 0.4))
    saw_rate_limit: str | None = None

    for fid, list_title in candidates[: max(1, max_guides_to_try)]:
        if use_delay:
            time.sleep(polite_delay)
        try:
            st, detail_html = _steam_get_html(_STEAM_GUIDE_DETAIL_URL.format(fid=fid), http, is_live=is_live)
        except AdapterError:
            continue
        if st == 429:
            saw_rate_limit = list_title
            break
        if st != 200 or not detail_html:
            continue
        entries, missables = parse_steam_guide_html(detail_html, known_titles)
        if not entries and not missables:
            continue
        guide_title, author_credit = extract_steam_guide_credit(detail_html)
        source_label = f'Steam Community Guide by {author_credit} ("{guide_title}")'
        res = GuideFetchResult(
            guide_title=guide_title,
            guide_slug=f"steam-guide-{fid}",
            source_label=source_label,
            entries=entries,
            missable_titles=frozenset(missables),
            guide_author=author_credit,
        )
        if best_result is None or (len(res.entries), len(res.missable_titles)) > (
            len(best_result.entries),
            len(best_result.missable_titles),
        ):
            best_result = res
        if len(res.entries) >= good_enough:
            break

    if best_result is None and saw_rate_limit is not None:
        raise GuideRateLimitError(
            f'Steam Community found "{saw_rate_limit}" but temporarily rate-limited guide downloads (HTTP 429). '
            "Wait about 60 seconds and try again."
        )

    return best_result


def _resolve_steam_appid_for_game(
    conn: sqlite3.Connection,
    game_id: int,
    game_name: str,
    *,
    allow_remote_search: bool = False,
    data_dir: Path | None = None,
) -> str | None:
    row = conn.execute(
        "SELECT external_id FROM game_external_ids WHERE game_id = ? AND platform = 'steam' LIMIT 1",
        (game_id,),
    ).fetchone()
    if row and str(row["external_id"] or "").strip().isdigit():
        return str(row["external_id"]).strip()
    for arow in conn.execute(
        "SELECT key FROM achievements WHERE game_id = ? AND lower(coalesce(platform, '')) = 'steam' LIMIT 10",
        (game_id,),
    ).fetchall():
        m = _STEAM_KEY_APPID_RE.match(str(arow["key"] or ""))
        if m:
            return m.group(1)
    if allow_remote_search and game_name.strip():
        resolved_dir = data_dir
        if resolved_dir is None:
            try:
                db_row = conn.execute("PRAGMA database_list").fetchone()
                db_file = str(db_row[2] or "").strip() if db_row and len(db_row) > 2 else ""
                if db_file and db_file != ":memory:":
                    resolved_dir = Path(db_file).parent
            except sqlite3.Error:
                resolved_dir = None
        if resolved_dir is not None:
            try:
                from .adapters.steam import search_steam_app_by_title
                from .plugins import PluginDisabledError

                hit = search_steam_app_by_title(game_name, data_dir=resolved_dir)
                if hit is not None:
                    return str(hit.app_id)
            except (AdapterError, PluginDisabledError, OSError):
                return None
    return None


def sync_how_to_earn_for_game(
    conn: sqlite3.Connection,
    game_id: int,
    *,
    fetcher: HttpFetcher | None = None,
    prefer_steam_community: bool = False,
    data_dir: Path | None = None,
) -> GuideSyncSummary:
    """Fetch and cache 'How to earn' walkthroughs + missable flags for ``game_id``.

    Checks PowerPyx first (unless ``prefer_steam_community=True``), and whenever
    PowerPyx does not cover the game or leaves achievements missing walkthrough /
    missable info, automatically falls back to Steam Community Achievement Guides
    and credits the guide uploader in ``how_to_earn_source``.
    """
    grow = conn.execute("SELECT id, name FROM games WHERE id = ?", (game_id,)).fetchone()
    if grow is None:
        raise ValueError(f"no game with id {game_id}")
    game_name = str(grow["name"])

    ach_rows = conn.execute(
        "SELECT id, title, how_to_earn, how_to_earn_source, missable FROM achievements WHERE game_id = ?",
        (game_id,),
    ).fetchall()
    if not ach_rows:
        return GuideSyncSummary(
            game_id=game_id,
            game_name=game_name,
            matched=0,
            total_parsed=0,
            guide_title=None,
            source_label=None,
            missable_marked=0,
            guide_author=None,
        )

    known_titles = list(dict.fromkeys(str(r["title"] or "").strip() for r in ach_rows if str(r["title"] or "").strip()))
    norm_to_rows: dict[str, list[sqlite3.Row]] = {}
    for row in ach_rows:
        norm = normalize_achievement_title(str(row["title"] or ""))
        if norm:
            norm_to_rows.setdefault(norm, []).append(row)

    results: list[GuideFetchResult] = []
    if not prefer_steam_community:
        pp = fetch_powerpyx_trophy_guide(game_name, fetcher=fetcher)
        if pp is not None:
            results.append(pp)

    pp_covered: set[str] = set()
    if results:
        for raw_t in results[0].entries:
            n = normalize_achievement_title(raw_t)
            if n in norm_to_rows:
                pp_covered.add(n)

    # Fall back to Steam Community Achievement Guide whenever PowerPyx didn't cover the game
    # or left >25% of achievements without requirements / uncertain missable status!
    need_steam = (not results) or (len(norm_to_rows) > 0 and (len(pp_covered) / len(norm_to_rows)) < 0.75)
    if need_steam:
        steam_appid = _resolve_steam_appid_for_game(
            conn,
            game_id,
            game_name,
            allow_remote_search=(fetcher is None),
            data_dir=data_dir,
        )
        if steam_appid:
            try:
                sc = fetch_steam_community_guide(steam_appid, known_titles, fetcher=fetcher)
            except GuideRateLimitError:
                if not results:
                    raise
                sc = None
            if sc is not None:
                results.append(sc)

    if not results:
        return GuideSyncSummary(
            game_id=game_id,
            game_name=game_name,
            matched=0,
            total_parsed=0,
            guide_title=None,
            source_label=None,
            missable_marked=0,
            guide_author=None,
        )

    merged_entries: dict[str, tuple[str, str]] = {}
    merged_missables: set[str] = set()
    for res in results:
        merged_missables.update(res.missable_titles)
        for raw_title, summary in res.entries.items():
            norm = normalize_achievement_title(raw_title)
            if norm and norm not in merged_entries:
                merged_entries[norm] = (summary, res.source_label)

    matched_titles: set[str] = set()
    missable_titles_marked: set[str] = set()
    guide_updates: list[tuple[str, str, int]] = []
    missable_ids: list[tuple[int,]] = []

    for norm, rows in norm_to_rows.items():
        entry_pair = merged_entries.get(norm)
        is_miss = norm in merged_missables
        for row in rows:
            aid = int(row["id"])
            if is_miss and not int(row["missable"] or 0):
                missable_ids.append((aid,))
                missable_titles_marked.add(norm)
            if str(row["how_to_earn_source"] or "").lower() == "user":
                continue
            if entry_pair is not None:
                guide_text, src_label = entry_pair
                guide_updates.append((guide_text, src_label, aid))
                matched_titles.add(norm)

    if guide_updates or missable_ids:
        with transaction(conn):
            if guide_updates:
                conn.executemany(
                    "UPDATE achievements SET how_to_earn = ?, how_to_earn_source = ? WHERE id = ?",
                    guide_updates,
                )
            if missable_ids:
                conn.executemany(
                    "UPDATE achievements SET missable = 1 WHERE id = ?",
                    missable_ids,
                )

    chosen = results[0]
    if len(results) > 1 and not pp_covered:
        chosen = results[1]
    elif len(results) > 1:
        combined_title = f"{results[0].guide_title} + {results[1].guide_title}"
        combined_src = f"{results[0].source_label} + {results[1].source_label}"
        return GuideSyncSummary(
            game_id=game_id,
            game_name=game_name,
            matched=len(matched_titles),
            total_parsed=sum(len(r.entries) for r in results),
            guide_title=combined_title,
            source_label=combined_src,
            missable_marked=len(missable_titles_marked),
            guide_author=results[1].guide_author or results[0].guide_author,
        )

    return GuideSyncSummary(
        game_id=game_id,
        game_name=game_name,
        matched=len(matched_titles),
        total_parsed=len(chosen.entries),
        guide_title=chosen.guide_title,
        source_label=chosen.source_label,
        missable_marked=len(missable_titles_marked),
        guide_author=chosen.guide_author,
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
