"""Local game icon extraction & caching (100% pure Python stdlib).

Priority order for populating ``games.icon_path`` (always served locally under
``/api/icons/...`` so strict CSP ``img-src 'self'`` stays intact):

1. Explicit ``games.icon_url`` (e.g. Sony PSN ``trophyTitleIconUrl``) cached
   via the allowlisted HTTPS icon cache.
2. Official Steam game art: local Steam ``appcache/librarycache/<appid>/`` art
   (100% offline) or, when ``download_remote=True``, official Steam store
   ``header.jpg`` / ``library_600x900.jpg``.
3. Fallback for manually added / non-Steam / custom ``.exe`` games: embedded
   Windows PE ``RT_GROUP_ICON`` / ``RT_ICON`` extracted read-only
   (``LOAD_LIBRARY_AS_DATAFILE`` — never executes code).

Achievement/trophy icons are never reused as game icons.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import hashlib
import os
import sqlite3
import struct
import sys
import threading
import zlib
from dataclasses import dataclass
from pathlib import Path

from .adapters import AdapterError, HttpFetcher, UrllibFetcher
from .db import transaction
from .discovery import find_exes, find_steam_root
from .icons import (
    ALLOWED_ICON_HOST_SUFFIXES,
    ALLOWED_ICON_HOSTS,
    MAX_ICON_BYTES,
    detect_image_ext,
    download_icon,
    is_safe_cached_relpath,
)

_LOAD_LIBRARY_AS_DATAFILE = 0x00000002
_RT_ICON = 3
_RT_GROUP_ICON = 14
_STEAM_STORE_HEADER = "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps"


@dataclass(frozen=True)
class GameIconSummary:
    extracted_exe: int
    from_steam_cache: int
    downloaded: int
    from_trophy_fallback: int
    already_set: int
    failed: int


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _rgba_to_png(width: int, height: int, rgba_rows: list[bytes]) -> bytes:
    """Encode top-down RGBA scanlines into a standard PNG using only stdlib zlib."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + r for r in rgba_rows)
    idat = zlib.compress(raw, level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def dib_icon_to_png(dib: bytes) -> bytes | None:
    """Convert a Windows ``RT_ICON`` 32-bit or 24-bit DIB resource to RGBA PNG bytes."""
    if len(dib) < 40:
        return None
    bi_size, width, height_raw, _planes, bpp, compression = struct.unpack_from("<IiiHHI", dib, 0)
    if bi_size < 40 or compression != 0 or width <= 0 or width > 512:
        return None
    # Icon DIB heights are doubled (XOR bitmap + AND transparency mask)
    top_down = height_raw < 0
    total_h = abs(height_raw)
    height = total_h // 2 if total_h == width * 2 else total_h
    if height <= 0 or height > 512 or bpp not in (24, 32):
        return None

    pixel_offset = bi_size
    row_stride = ((width * bpp + 31) // 32) * 4
    xor_size = row_stride * height
    if pixel_offset + xor_size > len(dib):
        return None

    and_stride = ((width + 31) // 32) * 4
    and_offset = pixel_offset + xor_size
    has_and_mask = (and_offset + and_stride * height) <= len(dib)

    # Check whether 32-bit icon actually carries non-zero alpha
    use_alpha_byte = False
    if bpp == 32:
        for y in range(height):
            base = pixel_offset + y * row_stride
            for x in range(width):
                if dib[base + x * 4 + 3] != 0:
                    use_alpha_byte = True
                    break
            if use_alpha_byte:
                break

    rgba_rows: list[bytes] = []
    for out_y in range(height):
        src_y = out_y if top_down else (height - 1 - out_y)
        base = pixel_offset + src_y * row_stride
        and_base = and_offset + src_y * and_stride
        row = bytearray(width * 4)
        for x in range(width):
            if bpp == 32:
                b = dib[base + x * 4]
                g = dib[base + x * 4 + 1]
                r = dib[base + x * 4 + 2]
                a = dib[base + x * 4 + 3] if use_alpha_byte else 255
            else:
                b = dib[base + x * 3]
                g = dib[base + x * 3 + 1]
                r = dib[base + x * 3 + 2]
                a = 255
            if not use_alpha_byte and has_and_mask:
                mask_bit = (dib[and_base + (x // 8)] >> (7 - (x % 8))) & 1
                if mask_bit:
                    a = 0
            row[x * 4] = r
            row[x * 4 + 1] = g
            row[x * 4 + 2] = b
            row[x * 4 + 3] = a
        rgba_rows.append(bytes(row))

    return _rgba_to_png(width, height, rgba_rows)


def extract_exe_icon_png(exe_path: Path) -> bytes | None:
    """Extract the highest-res icon from a Windows ``.exe`` as PNG bytes (read-only)."""
    if sys.platform != "win32" or not exe_path.is_file():
        return None
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    kernel32.LoadLibraryExW.restype = wintypes.HMODULE
    kernel32.FreeLibrary.argtypes = [wintypes.HMODULE]
    kernel32.FindResourceW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p]
    kernel32.FindResourceW.restype = wintypes.HRSRC
    kernel32.SizeofResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    kernel32.SizeofResource.restype = wintypes.DWORD
    kernel32.LoadResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    kernel32.LoadResource.restype = wintypes.HGLOBAL
    kernel32.LockResource.argtypes = [wintypes.HGLOBAL]
    kernel32.LockResource.restype = ctypes.c_void_p
    enum_cb_t = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
    )
    kernel32.EnumResourceNamesW.argtypes = [
        wintypes.HMODULE,
        ctypes.c_void_p,
        enum_cb_t,
        ctypes.c_void_p,
    ]
    kernel32.EnumResourceNamesW.restype = wintypes.BOOL

    hmod = kernel32.LoadLibraryExW(str(exe_path), None, _LOAD_LIBRARY_AS_DATAFILE)
    if not hmod:
        return None
    try:
        groups: list[int] = []

        @enum_cb_t
        def _cb(_h, _t, name, _p):
            if name:
                groups.append(name)
            return False  # first icon group is the main application icon

        kernel32.EnumResourceNamesW(hmod, ctypes.c_void_p(_RT_GROUP_ICON), _cb, None)
        if not groups:
            return None
        hrsrc = kernel32.FindResourceW(hmod, ctypes.c_void_p(groups[0]), ctypes.c_void_p(_RT_GROUP_ICON))
        if not hrsrc:
            return None
        sz = kernel32.SizeofResource(hmod, hrsrc)
        if sz < 6:
            return None
        ptr = kernel32.LockResource(kernel32.LoadResource(hmod, hrsrc))
        if not ptr:
            return None
        gdata = ctypes.string_at(ptr, sz)
        _res, _rtype, count = struct.unpack_from("<HHH", gdata, 0)
        candidates: list[tuple[int, int, int, int]] = []
        for i in range(count):
            off = 6 + i * 14
            if off + 14 > len(gdata):
                break
            w, h, _cc, _r, _p, bpp, _bsz, nid = struct.unpack_from("<BBBBHHIH", gdata, off)
            w = w or 256
            h = h or 256
            candidates.append((w * h, bpp, _bsz, nid))
        candidates.sort(reverse=True)

        for _area, _bpp, _bsz, nid in candidates:
            irsrc = kernel32.FindResourceW(hmod, ctypes.c_void_p(nid), ctypes.c_void_p(_RT_ICON))
            if not irsrc:
                continue
            isz = kernel32.SizeofResource(hmod, irsrc)
            if isz <= 0 or isz > MAX_ICON_BYTES:
                continue
            iptr = kernel32.LockResource(kernel32.LoadResource(hmod, irsrc))
            if not iptr:
                continue
            idata = ctypes.string_at(iptr, isz)
            if idata.startswith(b"\x89PNG\r\n\x1a\n"):
                return idata
            png = dib_icon_to_png(idata)
            if png is not None:
                return png
        return None
    finally:
        kernel32.FreeLibrary(hmod)


def _save_icon_bytes(data: bytes, *, key: str, cache_dir: Path, subdir: str = "games") -> str | None:
    if len(data) > MAX_ICON_BYTES:
        return None
    ext = detect_image_ext(data)
    if ext is None:
        return None
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    target_dir = cache_dir / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{digest}{ext}"
    if not target.is_file():
        tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
        except OSError:
            tmp.unlink(missing_ok=True)
            if target.is_file():
                return f"{subdir}/{target.name}"
            return None
    return f"{subdir}/{target.name}"


def find_local_steam_game_art(app_id: str, steam_root: Path | None = None) -> Path | None:
    """Locate an offline cached Steam icon/header under ``<Steam>/appcache/librarycache``."""
    root = steam_root or find_steam_root()
    if root is None:
        return None
    lc = root / "appcache" / "librarycache"
    if not lc.is_dir():
        return None
    app_dir = lc / str(app_id)
    if app_dir.is_dir():
        # Prefer square/capsule/header images in deterministic order
        for preferred in ("header.jpg", "library_600x900.jpg", "library_capsule.jpg"):
            p = app_dir / preferred
            if p.is_file():
                return p
        # Top-level hashed .jpg is typically Steam's square app icon
        for p in sorted(app_dir.glob("*.jpg")):
            if "hero" not in p.name.lower() and "blur" not in p.name.lower():
                return p
        for p in sorted(app_dir.glob("*.png")):
            if "logo" not in p.name.lower():
                return p
    for flat in (f"{app_id}_icon.jpg", f"{app_id}_header.jpg", f"{app_id}_library_600x900.jpg"):
        p = lc / flat
        if p.is_file():
            return p
    return None


def _locate_game_exe(conn: sqlite3.Connection, game_id: int) -> Path | None:
    rows = conn.execute(
        "SELECT exe_path, install_dir FROM game_executables WHERE game_id = ? AND excluded = 0 ORDER BY id",
        (game_id,),
    ).fetchall()
    for r in rows:
        if r["exe_path"]:
            p = Path(r["exe_path"])
            if p.is_file():
                return p
    for r in rows:
        if r["install_dir"]:
            d = Path(r["install_dir"])
            if d.is_dir():
                exes, _ = find_exes(d)
                if exes:
                    return exes[0]
    return None


def _fallback_trophy_icon(conn: sqlite3.Connection, game_id: int) -> str | None:
    """Pick the game's cached Platinum trophy icon, else any cached achievement icon."""
    row = conn.execute(
        """
        SELECT icon_path
        FROM achievements
        WHERE game_id = ? AND icon_path IS NOT NULL
        ORDER BY CASE lower(coalesce(grade, ''))
                     WHEN 'platinum' THEN 0
                     WHEN 'gold' THEN 1
                     ELSE 2
                 END, id
        LIMIT 1
        """,
        (game_id,),
    ).fetchone()
    if row and is_safe_cached_relpath(str(row["icon_path"])):
        return str(row["icon_path"])
    return None


def sync_game_icons(
    conn: sqlite3.Connection,
    *,
    cache_dir: Path,
    fetcher: HttpFetcher | None = None,
    steam_root: Path | None = None,
    game_id: int | None = None,
    download_remote: bool = True,
    force: bool = False,
    exe_extractor=extract_exe_icon_png,
    max_workers: int = 8,
) -> GameIconSummary:
    """Populate ``games.icon_path`` using official art first (PSN -> Steam -> .exe fallback)."""
    sql = "SELECT id, name, icon_url, icon_path FROM games"
    params: tuple = ()
    if game_id is not None:
        sql += " WHERE id = ?"
        params = (game_id,)
    sql += " ORDER BY id"
    games = conn.execute(sql, params).fetchall()

    steam_links = {
        int(r["game_id"]): str(r["external_id"])
        for r in conn.execute("SELECT game_id, external_id FROM game_external_ids WHERE platform = 'steam'")
    }

    extracted_exe = 0
    from_steam_cache = 0
    downloaded = 0
    from_trophy = 0
    already_set = 0
    failed = 0
    updates: list[tuple[str | None, int]] = []

    work_items: list[tuple[int, str | None, str | None, str | None, Path | None]] = []
    for g in games:
        gid = int(g["id"])
        existing_rel = str(g["icon_path"]) if g["icon_path"] else None
        # Real game icons live under "games/". Any non-"games/" path (e.g. legacy "psn/" or
        # "steam/" achievement/trophy fallback icons) must be replaced with real game art or cleared.
        if (
            not force
            and existing_rel
            and existing_rel.startswith("games/")
            and is_safe_cached_relpath(existing_rel)
        ):
            if (cache_dir / existing_rel).is_file():
                already_set += 1
                continue
        icon_url = str(g["icon_url"]) if g["icon_url"] else None
        aid = steam_links.get(gid)
        # Pre-resolve exe path on the main thread (SQLite connection stays single-threaded)
        exe_path = _locate_game_exe(conn, gid)
        work_items.append((gid, icon_url, existing_rel, aid, exe_path))

    shared_http = fetcher or UrllibFetcher(
        ALLOWED_ICON_HOSTS, allowed_suffixes=ALLOWED_ICON_HOST_SUFFIXES
    )

    def _resolve_one(
        item: tuple[int, str | None, str | None, str | None, Path | None],
    ) -> tuple[int, str | None, str | None, str]:
        gid, icon_url, existing_rel, aid, exe_path = item
        chosen: str | None = None
        kind = "failed"

        # 1. Official PSN / explicit game cover icon_url
        if icon_url and download_remote:
            try:
                rel, _ = download_icon(icon_url, platform="games", cache_dir=cache_dir, fetcher=shared_http)
                chosen = rel
                kind = "downloaded"
            except AdapterError:
                pass

        # 2. Official Steam game art (local librarycache first, then official Steam CDN)
        if chosen is None and aid is not None:
            local_art = find_local_steam_game_art(aid, steam_root=steam_root)
            if local_art is not None:
                try:
                    rel = _save_icon_bytes(
                        local_art.read_bytes(), key=f"steam_local:{aid}:{local_art.name}", cache_dir=cache_dir
                    )
                    if rel:
                        chosen = rel
                        kind = "steam_cache"
                except OSError:
                    pass
            if chosen is None and download_remote:
                for suffix in ("header.jpg", "library_600x900.jpg"):
                    try:
                        rel, _ = download_icon(
                            f"{_STEAM_STORE_HEADER}/{aid}/{suffix}",
                            platform="games",
                            cache_dir=cache_dir,
                            fetcher=shared_http,
                        )
                        chosen = rel
                        kind = "downloaded"
                        break
                    except AdapterError:
                        continue

        # 3. Fallback for manually added / non-PSN / non-Steam games: local Windows .exe icon
        if chosen is None and exe_path is not None:
            png = exe_extractor(exe_path)
            if png:
                rel = _save_icon_bytes(png, key=f"exe:{gid}:{exe_path}", cache_dir=cache_dir)
                if rel:
                    chosen = rel
                    kind = "exe"

        return gid, chosen, existing_rel, kind

    use_pool = fetcher is None and len(work_items) > 1 and max_workers > 1
    if use_pool:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(work_items))) as pool:
            results = list(pool.map(_resolve_one, work_items))
    else:
        results = [_resolve_one(it) for it in work_items]

    for gid, chosen, existing_rel, kind in results:
        if chosen is not None:
            updates.append((chosen, gid))
            if kind == "downloaded":
                downloaded += 1
            elif kind == "steam_cache":
                from_steam_cache += 1
            elif kind == "exe":
                extracted_exe += 1
        else:
            if existing_rel is not None:
                updates.append((None, gid))
            failed += 1

    if updates:
        with transaction(conn):
            conn.executemany("UPDATE games SET icon_path = ? WHERE id = ?", updates)

    return GameIconSummary(
        extracted_exe=extracted_exe,
        from_steam_cache=from_steam_cache,
        downloaded=downloaded,
        from_trophy_fallback=from_trophy,
        already_set=already_set,
        failed=failed,
    )


def save_custom_game_icon(
    conn: sqlite3.Connection,
    game_id: int,
    image_bytes: bytes,
    *,
    cache_dir: Path,
) -> str:
    """Validate and save a user-selected raster image (PNG/JPEG/WebP/GIF) as a game's cover icon."""
    if not image_bytes:
        raise ValueError("image file is empty")
    if len(image_bytes) > MAX_ICON_BYTES:
        raise ValueError(f"image exceeds maximum size ({MAX_ICON_BYTES // (1024 * 1024)} MiB)")
    ext = detect_image_ext(image_bytes)
    if ext is None:
        raise ValueError("unsupported image format (use PNG, JPEG, WebP, or GIF)")
    content_hash = hashlib.sha256(image_bytes).hexdigest()
    rel = _save_icon_bytes(image_bytes, key=f"custom:{game_id}:{content_hash}", cache_dir=cache_dir)
    if rel is None:
        raise ValueError("could not write custom icon to local cache")
    with transaction(conn):
        cur = conn.execute("UPDATE games SET icon_path = ? WHERE id = ?", (rel, game_id))
        if cur.rowcount == 0:
            raise ValueError(f"no game with id {game_id}")
    return rel
