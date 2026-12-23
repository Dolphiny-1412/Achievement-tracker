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
_MIN_LOCAL_GAME_ART_PX = 128

_ASPECT_CACHE: dict[tuple[str, int, int], str] = {}
_ASPECT_LOCK = threading.Lock()


def read_image_dimensions(data: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` for PNG, JPEG, GIF, or WebP bytes (``(0, 0)`` if unknown)."""
    if not data or len(data) < 12:
        return (0, 0)
    # PNG: width/height at IHDR bytes 16..24
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else (0, 0)
    # GIF: little-endian width/height at bytes 6..10
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        w, h = struct.unpack("<HH", data[6:10])
        return (w, h) if w > 0 and h > 0 else (0, 0)
    # WebP: RIFF....WEBP (VP8 / VP8L / VP8X)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return (w, h)
        if chunk == b"VP8 " and len(data) >= 30:
            w, h = struct.unpack("<HH", data[26:30])
            return (w & 0x3FFF, h & 0x3FFF)
        if chunk == b"VP8L" and len(data) >= 25:
            bits = struct.unpack("<I", data[21:25])[0]
            return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    # JPEG: scan SOF0/SOF1/SOF2 markers
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i < n - 9:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2:
                break
            if marker in (0xC0, 0xC1, 0xC2) and i + 7 <= n:
                h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                return (w, h) if w > 0 and h > 0 else (0, 0)
            i += seg_len
    return (0, 0)


def classify_aspect(width: int, height: int) -> str:
    """Classify raster dimensions into ``'wide'``, ``'tall'``, or ``'square'``."""
    if width <= 0 or height <= 0:
        return "square"
    ratio = width / height
    if ratio >= 1.25:
        return "wide"
    if ratio <= 0.8:
        return "tall"
    return "square"


def cached_icon_aspect(cache_dir: Path, relpath: str | None) -> str:
    """Return ``'wide'``, ``'square'``, or ``'tall'`` for a locally cached icon (memoized)."""
    if not relpath or not is_safe_cached_relpath(relpath):
        return "square"
    target = cache_dir / relpath
    try:
        st = target.stat()
    except OSError:
        return "square"
    key = (relpath, st.st_size, st.st_mtime_ns)
    with _ASPECT_LOCK:
        hit = _ASPECT_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        with target.open("rb") as fh:
            head = fh.read(65536)
        w, h = read_image_dimensions(head)
        aspect = classify_aspect(w, h)
    except OSError:
        aspect = "square"
    with _ASPECT_LOCK:
        if len(_ASPECT_CACHE) > 2048:
            _ASPECT_CACHE.clear()
        _ASPECT_CACHE[key] = aspect
    return aspect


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


def _is_too_small_art(path: Path) -> bool:
    """Return True if a readable image is a tiny shortcut icon (<128px on both sides)."""
    try:
        with path.open("rb") as fh:
            w, h = read_image_dimensions(fh.read(65536))
    except OSError:
        return True
    if w == 0 or h == 0:
        return False  # Unparseable/test stub — let caller decide
    return max(w, h) < _MIN_LOCAL_GAME_ART_PX


def find_local_steam_game_art(app_id: str, steam_root: Path | None = None) -> Path | None:
    """Locate high-res offline cached Steam art under ``<Steam>/appcache/librarycache``."""
    root = steam_root or find_steam_root()
    if root is None:
        return None
    lc = root / "appcache" / "librarycache"
    if not lc.is_dir():
        return None
    app_dir = lc / str(app_id)
    if app_dir.is_dir():
        # Prefer crisp HD landscape capsules/headers and 2x covers; never grab 32x32 shortcut icons
        for preferred in (
            "capsule_616x353.jpg",
            "header.jpg",
            "library_600x900_2x.jpg",
            "library_600x900.jpg",
            "library_capsule.jpg",
        ):
            p = app_dir / preferred
            if p.is_file() and not _is_too_small_art(p):
                return p
        for p in sorted(app_dir.glob("*.jpg")):
            low = p.name.lower()
            if "hero" not in low and "blur" not in low and not _is_too_small_art(p):
                return p
        for p in sorted(app_dir.glob("*.png")):
            if "logo" not in p.name.lower() and not _is_too_small_art(p):
                return p
    for flat in (
        f"{app_id}_header.jpg",
        f"{app_id}_library_600x900.jpg",
        f"{app_id}_icon.jpg",
    ):
        p = lc / flat
        if p.is_file() and not _is_too_small_art(p):
            return p
    return None


def find_local_steam_hero_art(app_id: str, steam_root: Path | None = None) -> Path | None:
    """Locate official wide Steam ``library_hero.jpg`` (1920x620) in offline ``librarycache``."""
    root = steam_root or find_steam_root()
    if root is None:
        return None
    lc = root / "appcache" / "librarycache"
    if not lc.is_dir():
        return None
    for candidate in (
        lc / str(app_id) / "library_hero.jpg",
        lc / f"{app_id}_library_hero.jpg",
    ):
        if candidate.is_file() and not _is_too_small_art(candidate):
            return candidate
    return None


def find_local_steam_square_icon(app_id: str, steam_root: Path | None = None) -> Path | None:
    """Locate Steam's official small square shortcut icon under ``appcache/librarycache``."""
    root = steam_root or find_steam_root()
    if root is None:
        return None
    lc = root / "appcache" / "librarycache"
    if not lc.is_dir():
        return None
    flat_icon = lc / f"{app_id}_icon.jpg"
    if flat_icon.is_file():
        return flat_icon
    app_dir = lc / str(app_id)
    if not app_dir.is_dir():
        return None
    skip_tokens = ("header", "library_", "capsule", "hero", "blur", "logo")
    for pattern in ("*.jpg", "*.png"):
        for p in sorted(app_dir.glob(pattern)):
            low = p.name.lower()
            if any(tok in low for tok in skip_tokens):
                continue
            try:
                with p.open("rb") as fh:
                    w, h = read_image_dimensions(fh.read(65536))
            except OSError:
                continue
            if w > 0 and h > 0 and abs(w - h) <= max(w, h) * 0.15:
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
    """Populate ``games.icon_path`` (and ``games.hero_path`` for Steam) using highest-res official art."""
    sql = "SELECT id, name, icon_url, icon_path, hero_path, sidebar_icon_path FROM games"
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
    hero_updates: list[tuple[str | None, int]] = []
    sidebar_updates: list[tuple[str | None, int]] = []

    work_items: list[tuple[int, str | None, str | None, str | None, Path | None, bool, bool, bool]] = []
    for g in games:
        gid = int(g["id"])
        existing_rel = str(g["icon_path"]) if g["icon_path"] else None
        existing_hero = str(g["hero_path"]) if g["hero_path"] else None
        existing_side = str(g["sidebar_icon_path"]) if g["sidebar_icon_path"] else None
        aid = steam_links.get(gid)

        icon_ok = (
            not force
            and existing_rel is not None
            and existing_rel.startswith("games/")
            and is_safe_cached_relpath(existing_rel)
            and (cache_dir / existing_rel).is_file()
        )
        hero_ok = (
            aid is None
            or (
                not force
                and (
                    existing_hero == "none"
                    or (
                        existing_hero is not None
                        and existing_hero.startswith("games/")
                        and is_safe_cached_relpath(existing_hero)
                        and (cache_dir / existing_hero).is_file()
                    )
                )
            )
        )
        side_ok = (
            not force
            and existing_side is not None
            and existing_side.startswith("games/")
            and is_safe_cached_relpath(existing_side)
            and (cache_dir / existing_side).is_file()
        )
        if icon_ok and hero_ok and side_ok:
            already_set += 1
            continue
        icon_url = str(g["icon_url"]) if g["icon_url"] else None
        exe_path = None if (icon_ok and side_ok) else _locate_game_exe(conn, gid)
        work_items.append((gid, icon_url, existing_rel, aid, exe_path, icon_ok, hero_ok, side_ok))

    shared_http = fetcher or UrllibFetcher(
        ALLOWED_ICON_HOSTS, allowed_suffixes=ALLOWED_ICON_HOST_SUFFIXES
    )

    def _download_steam_hd_cover(aid: str) -> str | None:
        if not download_remote:
            return None
        for suffix in ("capsule_616x353.jpg", "header.jpg", "library_600x900_2x.jpg", "library_600x900.jpg"):
            try:
                rel, _ = download_icon(
                    f"{_STEAM_STORE_HEADER}/{aid}/{suffix}",
                    platform="games",
                    cache_dir=cache_dir,
                    fetcher=shared_http,
                )
                return rel
            except AdapterError:
                continue
        return None

    def _resolve_hero(aid: str | None) -> str | None:
        if aid is None:
            return None
        local_hero = find_local_steam_hero_art(aid, steam_root=steam_root)
        if local_hero is not None:
            try:
                rel = _save_icon_bytes(
                    local_hero.read_bytes(), key=f"steam_hero:{aid}", cache_dir=cache_dir
                )
                if rel:
                    return rel
            except OSError:
                pass
        if download_remote:
            try:
                rel, _ = download_icon(
                    f"{_STEAM_STORE_HEADER}/{aid}/library_hero.jpg",
                    platform="games",
                    cache_dir=cache_dir,
                    fetcher=shared_http,
                )
                return rel
            except AdapterError:
                pass
        return None

    def _resolve_sidebar_icon(
        gid: int, aid: str | None, chosen_cover: str | None, exe_path: Path | None
    ) -> str | None:
        # 1. Steam's official small square shortcut icon from local librarycache
        if aid is not None:
            sq = find_local_steam_square_icon(aid, steam_root=steam_root)
            if sq is not None:
                try:
                    rel = _save_icon_bytes(
                        sq.read_bytes(), key=f"steam_sq:{aid}:{sq.name}", cache_dir=cache_dir
                    )
                    if rel:
                        return rel
                except OSError:
                    pass
        # 2. If the official cover is already a crisp square (e.g. PS5 512x512), reuse it
        if chosen_cover is not None:
            try:
                with (cache_dir / chosen_cover).open("rb") as fh:
                    cw, ch = read_image_dimensions(fh.read(65536))
                if cw >= 256 and ch >= 256 and abs(cw - ch) <= max(cw, ch) * 0.15:
                    return chosen_cover
            except OSError:
                pass
        # 3. Local Windows .exe shortcut icon (transparent PNG extracted read-only)
        if exe_path is not None:
            png = exe_extractor(exe_path)
            if png:
                rel = _save_icon_bytes(png, key=f"exe:{gid}:{exe_path}", cache_dir=cache_dir)
                if rel:
                    return rel
        return None

    def _resolve_one(
        item: tuple[int, str | None, str | None, str | None, Path | None, bool, bool, bool],
    ) -> tuple[int, str | None, str | None, str, str | None, bool, str | None, bool]:
        gid, icon_url, existing_rel, aid, exe_path, icon_ok, hero_ok, side_ok = item
        chosen: str | None = existing_rel if icon_ok else None
        kind = "already_set" if icon_ok else "failed"

        if not icon_ok:
            psn_fallback: str | None = None
            # 1. Official PSN / explicit game cover icon_url
            if icon_url and download_remote:
                try:
                    rel, _ = download_icon(icon_url, platform="games", cache_dir=cache_dir, fetcher=shared_http)
                    # Check pixel dimensions: crisp PS5 (512x512) wins immediately;
                    # smaller PS4 (320x176) yields to HD Steam 616x353 when also linked on Steam.
                    pw, ph = (0, 0)
                    try:
                        with (cache_dir / rel).open("rb") as fh:
                            pw, ph = read_image_dimensions(fh.read(65536))
                    except OSError:
                        pass
                    if aid is not None and pw > 0 and max(pw, ph) < 400:
                        psn_fallback = rel
                    else:
                        chosen = rel
                        kind = "downloaded"
                except AdapterError:
                    pass

            # 2. Official Steam HD game art (remote 616x353 HD capsule preferred when online,
            #    local librarycache >= 128px offline)
            if chosen is None and aid is not None:
                if download_remote:
                    hd_rel = _download_steam_hd_cover(aid)
                    if hd_rel is not None:
                        chosen = hd_rel
                        kind = "downloaded"
                if chosen is None:
                    local_art = find_local_steam_game_art(aid, steam_root=steam_root)
                    if local_art is not None:
                        try:
                            rel = _save_icon_bytes(
                                local_art.read_bytes(),
                                key=f"steam_local:{aid}:{local_art.name}",
                                cache_dir=cache_dir,
                            )
                            if rel:
                                chosen = rel
                                kind = "steam_cache"
                        except OSError:
                            pass

            # 2b. Keep PS4 320x176 official PSN art if Steam HD wasn't available
            if chosen is None and psn_fallback is not None:
                chosen = psn_fallback
                kind = "downloaded"

            # 3. Fallback for manually added / non-PSN / non-Steam games: local Windows .exe icon
            if chosen is None and exe_path is not None:
                png = exe_extractor(exe_path)
                if png:
                    rel = _save_icon_bytes(png, key=f"exe:{gid}:{exe_path}", cache_dir=cache_dir)
                    if rel:
                        chosen = rel
                        kind = "exe"

        hero_rel: str | None = None
        if not hero_ok:
            hero_rel = _resolve_hero(aid)

        side_rel: str | None = None
        if not side_ok:
            side_rel = _resolve_sidebar_icon(gid, aid, chosen, exe_path)

        return gid, chosen, existing_rel, kind, hero_rel, hero_ok, side_rel, side_ok

    use_pool = fetcher is None and len(work_items) > 1 and max_workers > 1
    if use_pool:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(work_items))) as pool:
            results = list(pool.map(_resolve_one, work_items))
    else:
        results = [_resolve_one(it) for it in work_items]

    for gid, chosen, existing_rel, kind, hero_rel, hero_ok, side_rel, side_ok in results:
        if kind == "already_set":
            already_set += 1
        elif chosen is not None:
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
        if not hero_ok and hero_rel is not None:
            hero_updates.append((hero_rel, gid))
        if not side_ok and side_rel is not None:
            sidebar_updates.append((side_rel, gid))

    if updates or hero_updates or sidebar_updates:
        with transaction(conn):
            if updates:
                conn.executemany("UPDATE games SET icon_path = ? WHERE id = ?", updates)
            if hero_updates:
                conn.executemany("UPDATE games SET hero_path = ? WHERE id = ?", hero_updates)
            if sidebar_updates:
                conn.executemany("UPDATE games SET sidebar_icon_path = ? WHERE id = ?", sidebar_updates)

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


def use_sidebar_icon_as_cover(
    conn: sqlite3.Connection,
    game_id: int,
    *,
    cache_dir: Path,
    exe_extractor: Callable[[Path], bytes | None] = extract_exe_icon_png,
) -> str:
    """Copy a game's cached sidebar icon (or freshly extracted .exe icon) to its main cover ``icon_path``."""
    row = conn.execute(
        "SELECT id, sidebar_icon_path FROM games WHERE id = ?", (game_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no game with id {game_id}")
    side_rel = str(row["sidebar_icon_path"]) if row["sidebar_icon_path"] else None
    if not (
        side_rel
        and side_rel.startswith("games/")
        and is_safe_cached_relpath(side_rel)
        and (cache_dir / side_rel).is_file()
    ):
        side_rel = None
        exe_path = _locate_game_exe(conn, game_id)
        if exe_path is not None:
            png = exe_extractor(exe_path)
            if png:
                side_rel = _save_icon_bytes(
                    png, key=f"exe:{game_id}:{exe_path}", cache_dir=cache_dir
                )
    if side_rel is None:
        raise ValueError("This game doesn't have a sidebar icon yet — use Change Cover to pick an image.")
    with transaction(conn):
        conn.execute(
            "UPDATE games SET icon_path = ?, sidebar_icon_path = ? WHERE id = ?",
            (side_rel, side_rel, game_id),
        )
    return side_rel


def save_custom_game_hero(
    conn: sqlite3.Connection,
    game_id: int,
    image_bytes: bytes,
    *,
    cache_dir: Path,
) -> str:
    """Validate and save a user-selected raster image as a game's wide Hero Background Banner."""
    if not image_bytes:
        raise ValueError("image file is empty")
    if len(image_bytes) > MAX_ICON_BYTES:
        raise ValueError(f"image exceeds maximum size ({MAX_ICON_BYTES // (1024 * 1024)} MiB)")
    ext = detect_image_ext(image_bytes)
    if ext is None:
        raise ValueError("unsupported image format (use PNG, JPEG, WebP, or GIF)")
    content_hash = hashlib.sha256(image_bytes).hexdigest()
    rel = _save_icon_bytes(image_bytes, key=f"custom_hero:{game_id}:{content_hash}", cache_dir=cache_dir)
    if rel is None:
        raise ValueError("could not write custom hero banner to local cache")
    with transaction(conn):
        cur = conn.execute("UPDATE games SET hero_path = ? WHERE id = ?", (rel, game_id))
        if cur.rowcount == 0:
            raise ValueError(f"no game with id {game_id}")
    return rel


def clear_game_hero(conn: sqlite3.Connection, game_id: int) -> None:
    """Clear a game's Hero Background Banner and mark it ``'none'`` so future syncs keep it cleared."""
    with transaction(conn):
        cur = conn.execute("UPDATE games SET hero_path = 'none' WHERE id = ?", (game_id,))
        if cur.rowcount == 0:
            raise ValueError(f"no game with id {game_id}")
