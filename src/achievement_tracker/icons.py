"""Local achievement & trophy icon cache.

Why a local cache instead of remote image URLs in the dashboard:
* Keeps the dashboard 100% offline with strict CSP (``img-src 'self'``).
* Works from a USB drive in portable mode (stored under ``<data_dir>/cache/icons``).
* Validates every downloaded file's magic bytes (PNG/JPEG/WebP/GIF only — never
  SVG or HTML) and caps size at 2 MiB (enough for high-res 512x512 PS5 PNGs),
  so a remote CDN cannot inject script or exhaust disk/memory.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .adapters import AdapterError, HttpFetcher, UrllibFetcher
from .db import transaction

MAX_ICON_BYTES = 2 * 1024 * 1024

ALLOWED_ICON_HOSTS = frozenset(
    {
        "steamcdn-a.akamaihd.net",
        "media.steampowered.com",
        "media.retroachievements.org",
    }
)
ALLOWED_ICON_HOST_SUFFIXES = (
    ".steamstatic.com",
    ".playstation.com",
    ".playstation.net",
)

_SAFE_SEGMENT = re.compile(r"^[a-z0-9_-]{1,32}$")
_SAFE_FILENAME = re.compile(r"^[a-f0-9]{24}\.(png|jpg|webp|gif)$")

MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


@dataclass(frozen=True)
class IconCacheSummary:
    downloaded: int
    already_cached: int
    failed: int
    sample_error: str | None = None


def detect_image_ext(data: bytes) -> str | None:
    """Identify safe raster image formats from magic bytes (rejects SVG/HTML)."""
    if len(data) < 12:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def validate_icon_url(url: str) -> str:
    clean = url.strip()
    parts = urlsplit(clean)
    host = (parts.hostname or "").lower()
    allowed = host in ALLOWED_ICON_HOSTS or any(host.endswith(s) for s in ALLOWED_ICON_HOST_SUFFIXES)
    if parts.scheme != "https" or not allowed:
        raise AdapterError(f"icon URL host not allowlisted: {parts.hostname!r}")
    return clean


def is_safe_cached_relpath(relpath: str) -> bool:
    """Ensure a relative cache path has exactly ``<platform>/<hex>.<ext>``."""
    parts = relpath.split("/")
    if len(parts) != 2:
        return False
    return bool(_SAFE_SEGMENT.match(parts[0]) and _SAFE_FILENAME.match(parts[1]))


def _candidate_icon_urls(clean_url: str) -> list[str]:
    """Return official CDN candidates for legacy Steam achievement icon URLs.

    Steam's GetSchemaForGame/v2 still returns legacy ``steamcdn-a.akamaihd.net``
    (or ``media.steampowered.com``) URLs under ``/steamcommunity/public/images/apps/...``
    that return HTTP 404 for newer apps; Valve now serves those exact images from
    ``shared.fastly.steamstatic.com/community_assets/images/apps/...``.
    """
    parts = urlsplit(clean_url)
    host = (parts.hostname or "").lower()
    prefix = "/steamcommunity/public/"
    if host in {"steamcdn-a.akamaihd.net", "media.steampowered.com"} and parts.path.startswith(
        prefix
    ):
        tail = parts.path[len(prefix) :]
        return [
            f"https://shared.fastly.steamstatic.com/community_assets/{tail}",
            f"https://shared.akamai.steamstatic.com/community_assets/{tail}",
            clean_url,
        ]
    return [clean_url]


def download_icon(
    url: str,
    *,
    platform: str,
    cache_dir: Path,
    fetcher: HttpFetcher | None = None,
) -> tuple[str, bool]:
    """Download one icon into ``cache_dir/<platform>/<hash>.<ext>`` if missing.

    Returns ``(relative_posix_path, downloaded_now)``.
    """
    clean_url = validate_icon_url(url)
    plat = platform.strip().lower() or "misc"
    if not _SAFE_SEGMENT.match(plat):
        plat = "misc"

    digest = hashlib.sha256(clean_url.encode("utf-8")).hexdigest()[:24]
    plat_dir = cache_dir / plat
    for ext in (".png", ".jpg", ".webp", ".gif"):
        existing = plat_dir / f"{digest}{ext}"
        if existing.is_file():
            return f"{plat}/{existing.name}", False

    http = fetcher or UrllibFetcher(ALLOWED_ICON_HOSTS, allowed_suffixes=ALLOWED_ICON_HOST_SUFFIXES)
    last_err: str | None = None
    body: bytes | None = None
    ext: str | None = None
    for candidate in _candidate_icon_urls(clean_url):
        resp = http.get(candidate, timeout=15.0)
        if resp.status != 200:
            last_err = f"icon fetch failed (HTTP {resp.status})"
            continue
        if len(resp.body) > MAX_ICON_BYTES:
            last_err = f"icon exceeds {MAX_ICON_BYTES} bytes"
            continue
        detected = detect_image_ext(resp.body)
        if detected is None:
            last_err = "icon is not a supported raster image (PNG/JPEG/WebP/GIF)"
            continue
        body = resp.body
        ext = detected
        break
    if body is None or ext is None:
        raise AdapterError(last_err or "icon fetch failed")

    plat_dir.mkdir(parents=True, exist_ok=True)
    target = plat_dir / f"{digest}{ext}"
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        tmp.write_bytes(body)
        os.replace(tmp, target)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise AdapterError(f"could not save cached icon: {exc}") from exc
    return f"{plat}/{target.name}", True


def cache_icons_for_database(
    conn: sqlite3.Connection,
    *,
    cache_dir: Path,
    fetcher: HttpFetcher | None = None,
    game_id: int | None = None,
    platform: str | None = None,
    limit: int | None = None,
) -> IconCacheSummary:
    """Download all uncached ``icon_url`` / ``icon_locked_url`` rows into ``cache_dir``."""
    sql = """
        SELECT id, coalesce(platform, source) AS plat, icon_url, icon_path,
               icon_locked_url, icon_locked_path
        FROM achievements
        WHERE ((icon_url IS NOT NULL AND icon_path IS NULL)
            OR (icon_locked_url IS NOT NULL AND icon_locked_path IS NULL))
    """
    params: list = []
    if game_id is not None:
        sql += " AND game_id = ?"
        params.append(game_id)
    if platform is not None:
        sql += " AND lower(coalesce(platform, source)) = ?"
        params.append(platform.strip().lower())
    sql += " ORDER BY id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(1, limit))

    rows = conn.execute(sql, params).fetchall()
    downloaded = 0
    already = 0
    failed = 0
    sample_error: str | None = None
    updates: list[tuple[str | None, str | None, int]] = []
    clear_urls: list[tuple[str | None, str | None, int]] = []

    def _is_blank_dir_url(raw: str | None) -> bool:
        if not raw:
            return False
        path = urlsplit(raw.strip()).path
        return not path or path.endswith("/")

    for r in rows:
        plat = str(r["plat"] or "misc").lower()
        new_path = r["icon_path"]
        new_locked = r["icon_locked_path"]
        url_main = r["icon_url"]
        url_locked = r["icon_locked_url"]
        cleaned_main = None if _is_blank_dir_url(url_main) else url_main
        cleaned_locked = None if _is_blank_dir_url(url_locked) else url_locked
        if cleaned_main != url_main or cleaned_locked != url_locked:
            clear_urls.append((cleaned_main, cleaned_locked, int(r["id"])))

        if cleaned_main and not new_path:
            try:
                rel, was_new = download_icon(cleaned_main, platform=plat, cache_dir=cache_dir, fetcher=fetcher)
                new_path = rel
                if was_new:
                    downloaded += 1
                else:
                    already += 1
            except AdapterError as exc:
                failed += 1
                if sample_error is None:
                    sample_error = str(exc)

        if cleaned_locked and not new_locked:
            try:
                rel, was_new = download_icon(
                    cleaned_locked, platform=plat, cache_dir=cache_dir, fetcher=fetcher
                )
                new_locked = rel
                if was_new:
                    downloaded += 1
                else:
                    already += 1
            except AdapterError as exc:
                failed += 1
                if sample_error is None:
                    sample_error = str(exc)

        if new_path != r["icon_path"] or new_locked != r["icon_locked_path"]:
            updates.append((new_path, new_locked, int(r["id"])))

    if updates or clear_urls:
        with transaction(conn):
            if clear_urls:
                conn.executemany(
                    "UPDATE achievements SET icon_url = ?, icon_locked_url = ? WHERE id = ?",
                    clear_urls,
                )
            if updates:
                conn.executemany(
                    "UPDATE achievements SET icon_path = ?, icon_locked_path = ? WHERE id = ?",
                    updates,
                )

    return IconCacheSummary(
        downloaded=downloaded, already_cached=already, failed=failed, sample_error=sample_error
    )
