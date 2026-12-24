"""Offline game discovery and title resolution (operation (a): game detection).

Why this design:

* **100% offline and read-only.** Reads local Steam VDF/ACF manifests, Epic
  ``.item`` manifests, GOG ``goggame-*.info`` files, user-chosen game folders,
  and Windows PE file version strings on disk. Never contacts the network and
  never opens a handle to a running game process.
* **Title waterfall instead of raw ``.exe`` names.** Executables are often
  named ``b1.exe``, ``ktane.exe``, or ``Game.exe``. Titles resolve in order:
  1. Launcher manifest (Steam/Epic/GOG)
  2. Small bundled offline catalog
  3. Usable Windows PE ``ProductName`` / ``FileDescription`` (filtering engine
     placeholders like ``BootstrapPackagedGame``, ``Godot Engine``, ``${project_name}``)
  4. Top-level game folder name (cleaned conservatively)
  5. Fallback to ``.exe`` stem
* **Suggest before mutating.** Scanning returns :class:`ScanResult` without
  writing to SQLite; callers opt in explicitly to register discovered games.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from .db import transaction
from .processes import ProcessInfo, is_anticheat_process
from .registry import (
    RegistryError,
    add_alias,
    add_executable,
    add_game,
    find_game,
    find_game_by_external_id,
    find_game_loose,
    load_matcher,
    normalize_path,
    set_external_id,
)
from .timeutil import Clock, utc_now

#: Steam AppIDs for common non-game tools/redistributables/desktop companions
#: that run in the background or are not games. Users can still add them manually
#: or reclassify them from Apps -> Games in the UI.
SKIPPED_STEAM_APPIDS = frozenset(
    {
        "228980",   # Steamworks Common Redistributables
        "431960",   # Wallpaper Engine
        "3301060",  # Desktop Mate
        "250820",   # SteamVR
        "993090",   # Lossless Scaling
        "388080",   # Borderless Gaming
        "1811990",  # VTube Studio
        "365670",   # Blender
        "431730",   # Aseprite
        "629520",   # Soundpad
        "1070560",  # Steam Linux Runtime
        "1391110",  # Steam Linux Runtime - Soldier
        "1628350",  # Steam Linux Runtime - Sniper
    }
)

#: Known non-game desktop apps, utilities, and launchers (lowercase normalized).
NON_GAME_APP_TITLES = frozenset(
    {
        "wallpaper engine",
        "desktop mate",
        "minecraft launcher",
        "lossless scaling",
        "borderless gaming",
        "steamvr",
        "vtube studio",
        "crosshair x",
        "obs studio",
        "msi afterburner",
        "discord",
        "blender",
        "aseprite",
        "soundpad",
        "fxsound",
        "voicemod",
        "lively wallpaper",
        "live2dviewerex",
        "translucenttb",
        "rainmeter",
        "wemod",
        "cheat engine",
        "playnite",
        "heroic games launcher",
        "epic games launcher",
        "ea app",
        "ubisoft connect",
        "gog galaxy",
        "riot client",
        "battle.net",
        "hoyoplay",
        "xbox app",
        "steamworks common redistributables",
    }
)
NON_GAME_APP_SUFFIXES = (
    " launcher",
    " redistributable",
    " redistributables",
    " dedicated server",
    " sdk",
)
NON_GAME_APP_EXES = frozenset(
    {
        "wallpaper32.exe",
        "wallpaper64.exe",
        "desktopmate.exe",
        "minecraftlauncher.exe",
        "gamelaunchhelper.exe",
        "riotclientservices.exe",
        "epicgameslauncher.exe",
        "goggalaxy.exe",
        "playnite.desktopapp.exe",
        "losslessscaling.exe",
        "borderlessgaming.exe",
        "vtubestudio.exe",
    }
)


def is_non_game_app(
    title: str | None,
    *,
    exe_name: str | None = None,
    steam_appid: str | None = None,
) -> bool:
    """Return True if an entry is a known non-game utility, desktop app, or launcher."""
    if steam_appid and str(steam_appid).strip() in SKIPPED_STEAM_APPIDS:
        return True
    if exe_name and Path(exe_name).name.strip().lower() in NON_GAME_APP_EXES:
        return True
    if title:
        low = re.sub(r"\s+", " ", title.strip().lower())
        # Strip trailing version tokens like "v1.10.4" when checking known app names
        base = re.sub(r"\s+v?\d+(?:\.\d+)+$", "", low).strip()
        if low in NON_GAME_APP_TITLES or base in NON_GAME_APP_TITLES:
            return True
        if any(base.endswith(sfx) for sfx in NON_GAME_APP_SUFFIXES):
            return True
    return False


def reclassify_known_apps(conn: sqlite3.Connection) -> list[str]:
    """Mark any already-registered non-game apps/launchers in SQLite as ``category = 'app'``."""
    ext_by_gid: dict[int, str] = {}
    for row in conn.execute("SELECT game_id, external_id FROM game_external_ids WHERE lower(platform) = 'steam'"):
        ext_by_gid[int(row["game_id"])] = str(row["external_id"])
    exe_by_gid: dict[int, list[str]] = {}
    for row in conn.execute("SELECT game_id, process_name, exe_path FROM game_executables WHERE excluded = 0"):
        gid = int(row["game_id"])
        if row["process_name"]:
            exe_by_gid.setdefault(gid, []).append(str(row["process_name"]))
        if row["exe_path"]:
            exe_by_gid.setdefault(gid, []).append(Path(str(row["exe_path"])).name)

    changed: list[str] = []
    rows = conn.execute("SELECT id, name FROM games WHERE category = 'game'").fetchall()
    with transaction(conn):
        for r in rows:
            gid = int(r["id"])
            name = str(r["name"])
            exes = exe_by_gid.get(gid, [])
            is_app = is_non_game_app(name, steam_appid=ext_by_gid.get(gid)) or any(
                is_non_game_app(None, exe_name=e) for e in exes
            )
            if is_app:
                conn.execute("UPDATE games SET category = 'app' WHERE id = ?", (gid,))
                changed.append(name)
    return changed

#: Directory names skipped while walking a game install tree.
IGNORED_DIRS = frozenset(
    {
        "__pycache__",
        "_commonredist",
        "_redist",
        "redist",
        "directx",
        "vcredist",
        "easyanticheat",
        "battleye",
        "crashreportclient",
        "renpy",
        "lib",
    }
)

#: Helper/crash/installer executables excluded from game discovery.
IGNORED_EXES = frozenset(
    {
        "unitycrashhandler64.exe",
        "unitycrashhandler32.exe",
        "zfgamebrowser.exe",
        "crashreportclient.exe",
        "crashreporter.exe",
        "crashpad_handler.exe",
        "crs-handler.exe",
        "crs-uploader.exe",
        "crs-video.exe",
        "ue4prereqsetup_x64.exe",
        "ueprereqsetup_x64.exe",
        "vc_redist.x64.exe",
        "vc_redist.x86.exe",
        "vcredist_x64.exe",
        "vcredist_x86.exe",
        "dxsetup.exe",
        "dotnetfx35.exe",
        "dotnetfx3_x64.exe",
        "oalinst.exe",
        "quicksfv.exe",
        "unins000.exe",
        "uninstall.exe",
        "hyp.exe",
        "hyphelper.exe",
        "easyanticheat_eos_setup.exe",
        "easyanticheat_setup.exe",
        "start_protected_game.exe",
        "eosbootstrapper.exe",
        "egsauthlauncher.exe",
        "battleye_launcher.exe",
        "beservice.exe",
        "beservice_x64.exe",
        "launcher.exe",
        "redprelauncher.exe",
        "dmclauncher.exe",
        "plutonium.exe",
        "p4populatedepot.exe",
        "unrealfrontend.exe",
        "swarmagent.exe",
        "statsviewer.exe",
        "rustugc.exe",
        "memleakcheckdiffer.exe",
        "shaderkeytool.exe",
        "python.exe",
        "pythonw.exe",
        "chardetect.exe",
        "zsync.exe",
        "zsyncmake.exe",
        "hlds.exe",
        "hltv.exe",
        "vconsole2.exe",
        "godotworkshoputility.exe",
        "config.exe",
        "register.exe",
        "language selector.exe",
        "pcnsl.exe",
        "hpatchz.exe",
        "modmaker.exe",
        "ffmpeg.exe",
        "ffplay.exe",
        "ffprobe.exe",
        "unrealcefsubprocess.exe",
        "7z.exe",
        "7za.exe",
        "elevate.exe",
        "createdump.exe",
        "d3dconfig.exe",
        "d3d12stateobjectcompiler.exe",
        "wallpaper32.exe",
        "wallpaper64.exe",
        "desktopmate.exe",
        "minecraftlauncher.exe",
        "gamelaunchhelper.exe",
        "riotclientservices.exe",
        "epicgameslauncher.exe",
        "goggalaxy.exe",
    }
)

IGNORED_SUBSTRINGS = (
    "unins",
    "crashhandler",
    "crashreport",
    "crashpad",
    "redist",
    "prereq",
    "setup",
    "updater",
    "installer",
    "bootstrapper",
    "cefprocess",
    "cefsubprocess",
    "webhelper",
    "artbook",
    "soundtrack",
    "benchmark",
    "dedicated_server",
    "voice editor",
    "mapcreator",
    "workshop",
    "bonuscontent",
    "console.exe",
    "stockfish",
)

#: Exclusion rules automatically attached when registering a game by install_dir.
DEFAULT_FOLDER_EXCLUDED_PROCESSES = (
    "UnityCrashHandler64.exe",
    "UnityCrashHandler32.exe",
    "ZFGameBrowser.exe",
    "crashpad_handler.exe",
    "CrashReportClient.exe",
    "crs-handler.exe",
    "crs-uploader.exe",
    "start_protected_game.exe",
    "EOSBootstrapper.exe",
    "REDprelauncher.exe",
    "UnrealCEFSubProcess.exe",
    "oalinst.exe",
    "QuickSFV.EXE",
)

GENERIC_PE_NAMES = frozenset(
    {
        "unrealengine",
        "unreal engine",
        "unrealengine3",
        "unrealengine4",
        "unrealengine5",
        "unity",
        "unityplayer",
        "godot engine",
        "made in gamemaker studio 2",
        "gamemaker",
        "wolf rpg editor",
        "bootstrappackagedgame",
        "microsoft",
        "microsoft corporation",
        "application",
        "game",
        "launcher",
        "client",
        "sentry native sdk",
        "openal installer",
        "quicksfv application",
    }
)

BAD_PE_SUFFIXES = (
    "launcher",
    "installer",
    "updater",
    "bootstrapper",
    "sdk",
    "engine",
    "editor",
    "tool",
)

KNOWN_CATALOG: dict[str, str] = {
    "zenlesszonezero.exe": "Zenless Zone Zero",
    "lethal company.exe": "Lethal Company",
    "valorant-win64-shipping.exe": "VALORANT",
    "eldenring.exe": "ELDEN RING",
    "nightreign.exe": "ELDEN RING NIGHTREIGN",
}


@dataclass(frozen=True)
class DiscoveredGame:
    title: str
    title_source: str  # "manifest" | "catalog" | "pe:ProductName" | "top_folder" | "exe_stem"
    launcher: str  # "Steam" | "Epic" | "Folder" | ...
    install_dir: Path
    primary_exe: Path | None
    candidate_exes: tuple[Path, ...] = ()
    steam_appid: str | None = None
    xbox_title_id: str | None = None


@dataclass(frozen=True)
class SkippedEntry:
    name: str
    path: Path
    reason: str


@dataclass
class ScanResult:
    games: list[DiscoveredGame] = field(default_factory=list)
    skipped: list[SkippedEntry] = field(default_factory=list)


@dataclass(frozen=True)
class RunningSuggestion:
    pid: int
    process_name: str
    exe_path: str
    suggested_title: str
    title_source: str
    install_dir: str | None


@dataclass(frozen=True)
class RegistrationSummary:
    added: list[tuple[int, str]]
    already_registered: list[str]
    skipped: list[tuple[str, str]]


# -- Win32 PE FileVersionInfo (read-only file metadata) -----------------------


def read_pe_version_strings(exe_path: Path) -> dict[str, str]:
    """Read ProductName and FileDescription from a Windows ``.exe`` on disk."""
    if sys.platform != "win32" or not exe_path.is_file():
        return {}
    try:
        version = ctypes.windll.version
        path_str = str(exe_path)
        size = version.GetFileVersionInfoSizeW(path_str, None)
        if not size:
            return {}
        buf = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(path_str, 0, size, buf):
            return {}

        lptr = ctypes.c_void_p()
        llen = ctypes.c_uint()
        lang, cp = 0x0409, 0x04B0
        if (
            version.VerQueryValueW(
                buf, r"\VarFileInfo\Translation", ctypes.byref(lptr), ctypes.byref(llen)
            )
            and llen.value >= 4
        ):
            pair = ctypes.cast(lptr, ctypes.POINTER(ctypes.c_uint16))
            lang, cp = pair[0], pair[1]

        out: dict[str, str] = {}
        for key in ("ProductName", "FileDescription"):
            sub = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\{key}"
            val_ptr = ctypes.c_void_p()
            val_len = ctypes.c_uint()
            if version.VerQueryValueW(buf, sub, ctypes.byref(val_ptr), ctypes.byref(val_len)):
                if val_len.value > 0:
                    # Split at first NUL: some PE resources report length past the terminator.
                    text = ctypes.wstring_at(val_ptr.value, val_len.value).split("\x00", 1)[0].strip()
                    if text:
                        out[key] = text
        return out
    except Exception:
        return {}


def is_usable_pe_title(val: str | None) -> bool:
    """Return True when a PE version string looks like a real game title."""
    if not val:
        return False
    low = val.strip().lower()
    if not low or low in GENERIC_PE_NAMES:
        return False
    if "${" in low or "{{" in low or low.endswith(".exe"):
        return False
    if any(low.endswith(s) for s in BAD_PE_SUFFIXES):
        return False
    if "gamemaker" in low or "anti-cheat" in low or "unreal" in low or "workshop" in low:
        return False
    return True


# -- Minimal Valve VDF / ACF parser -------------------------------------------

_VDF_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|(\{)|(\})')


def parse_vdf(text: str) -> dict[str, Any]:
    """Parse Steam's KeyValues text format into lowercase-keyed nested dicts."""
    stack: list[dict[str, Any]] = [{}]
    pending_key: str | None = None
    for match in _VDF_TOKEN.finditer(text):
        quoted, open_b, close_b = match.groups()
        if open_b:
            child: dict[str, Any] = {}
            if pending_key is not None:
                stack[-1][pending_key.lower()] = child
                pending_key = None
            stack.append(child)
        elif close_b:
            if len(stack) > 1:
                stack.pop()
        elif quoted is not None:
            val = quoted.replace(r"\\", "\\").replace(r"\"", '"')
            if pending_key is None:
                pending_key = val
            else:
                stack[-1][pending_key.lower()] = val
                pending_key = None
    return stack[0]


# -- Candidate executable filtering & title waterfall -------------------------


def is_ignored_exe(exe: Path) -> bool:
    low = exe.name.lower()
    if low in IGNORED_EXES:
        return True
    if any(sub in low for sub in IGNORED_SUBSTRINGS):
        return True
    if low.endswith("launcher.exe"):
        return True
    return False


def find_exes(folder: Path, *, max_depth: int = 5) -> tuple[list[Path], list[Path]]:
    """Return ``(candidates, ignored)`` ``.exe`` files under ``folder``."""
    if not folder.is_dir():
        return [], []
    candidates: list[Path] = []
    ignored: list[Path] = []
    base_depth = len(folder.parts)
    for root, dirs, files in os.walk(folder):
        depth = len(Path(root).parts) - base_depth
        if depth > max_depth:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d.lower() not in IGNORED_DIRS]
        for fname in files:
            if fname.lower().endswith(".exe"):
                p = Path(root) / fname
                if is_ignored_exe(p):
                    ignored.append(p)
                else:
                    candidates.append(p)

    def rank(p: Path) -> tuple[int, int, int]:
        low = p.name.lower()
        secondary = int(
            low.endswith(("-32.exe", "32.exe", "vr.exe", "server.exe"))
            or "legacy" in low
            or "editor" in low
        )
        size = p.stat().st_size if p.exists() else 0
        return (secondary, len(p.parts) - base_depth, -size)

    candidates.sort(key=rank)
    return candidates, ignored


_VERSION_TAIL = re.compile(
    r"[\s._-]+(v\d+(?:\.\d+)*|build[\s._-]*\d+|incl[\s._-].*)$", re.IGNORECASE
)
_ALNUM_ONLY_RE = re.compile(r"[^a-z0-9]+")
_EXE_SHIPPING_TAIL_RE = re.compile(
    r"(?:[-_\s]+(?:win64|win32|x64|x86|shipping|retail|release|dx11|dx12|vulkan|64bit|32bit))+$",
    re.IGNORECASE,
)
_GENERIC_FOLDER_NAMES = frozenset(
    {
        "new folder",
        "folder",
        "game",
        "games",
        "my games",
        "pc games",
        "installed games",
        "idk",
        "maybe",
        "stuff",
        "misc",
        "miscellaneous",
        "random",
        "other",
        "others",
        "test",
        "temp",
        "tmp",
        "download",
        "downloads",
        "desktop",
        "backup",
        "backups",
        "archive",
        "archives",
        "old",
        "new",
        "untitled",
        "extracted",
        "repack",
        "repacks",
        "portable",
        "pc",
        "win64",
        "win32",
        "windows",
        "windowsnoeditor",
        "windowsclient",
        "windowsserver",
        "x64",
        "x86",
        "bin",
        "binaries",
        "retail",
        "release",
        "build",
        "files",
        "data",
        "app",
        "apps",
        "play",
        "played",
        "playing",
        "backlog",
        "coop",
        "co-op",
        "multiplayer",
        "singleplayer",
        "indie",
        "rpg",
        "fps",
        "action",
        "horror",
        "asdf",
        "qwerty",
        "aaa",
        "zzz",
        "xxx",
    }
)
_GENERIC_EXE_STEMS = frozenset(
    {
        "game",
        "client",
        "main",
        "app",
        "start",
        "run",
        "play",
        "launcher",
        "bootstrap",
        "shipping",
        "win64",
        "x64",
        "bin",
        "retail",
        "release",
        "engine",
        "ue4game",
        "ue5game",
        "unity",
        "nw",
        "electron",
        "index",
        "b1",
    }
)
_GENERIC_ENGINE_DIR_NAMES = frozenset(
    {
        "game",
        "build",
        "app",
        "data",
        "client",
        "main",
        "win64",
        "win32",
        "windows",
        "windowsnoeditor",
        "windowsclient",
        "windowsserver",
        "x64",
        "x86",
        "engine",
        "ue4game",
        "ue5game",
        "project",
        "sandbox",
        "demo",
        "retail",
        "release",
    }
)


def _alnum_fold(text: str) -> str:
    return _ALNUM_ONLY_RE.sub("", text.casefold())


def _humanize_camel_name(raw: str) -> str:
    """Turn jammed CamelCase / underscored / shipping executable names into clean titles."""
    s = raw.strip()
    s = _EXE_SHIPPING_TAIL_RE.sub("", s).strip(" ._-")
    if not s:
        return raw.strip()
    if "_" in s and " " not in s:
        s = s.replace("_", " ")
    if " " not in s and any(c.islower() for c in s) and any(c.isupper() for c in s):
        s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
        s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    s = re.sub(r"\s+", " ", s).strip(" ._-")
    return s or raw.strip()


def looks_like_random_or_generic_folder(name: str | None) -> bool:
    """Return True when a folder name looks generic (``New folder (2)``, ``idk``) or random gibberish."""
    if not name:
        return True
    s = name.strip()
    if not s:
        return True
    low = re.sub(r"\s+", " ", s.lower())
    # Strip trailing copy numbers like "new folder (2)", "stuff 3", "game_1"
    stripped_copy = re.sub(r"[\s._-]*(?:\(\d+\)|\d+)$", "", low).strip(" ._-()")
    if low in _GENERIC_FOLDER_NAMES or stripped_copy in _GENERIC_FOLDER_NAMES:
        return True
    alnum = _alnum_fold(s)
    if len(alnum) <= 2 or alnum.isdigit():
        return True
    # Pure hex / hash-like IDs (e.g. "a8f9c2d1", "9f3b1e")
    if len(alnum) >= 6 and " " not in s and all(c in "0123456789abcdef" for c in alnum) and any(c.isdigit() for c in alnum):
        return True
    # Single token with random-looking digits mixed into short/gibberish letters (e.g. "xyz123", "a1b2c3", "dfg89h")
    if " " not in s:
        alpha_only = re.sub(r"[^a-z]", "", low)
        has_digits = any(c.isdigit() for c in alnum)
        if alpha_only and len(alpha_only) >= 5 and not any(v in alpha_only for v in "aeiouy"):
            return True
        if has_digits and alpha_only and len(alpha_only) <= 4 and not re.search(r"(?:^|[^0-9])(?:2|3|4|5|6|7|8|9|10|20\d\d|64)$", low):
            return True
        # Repeating single char or keyboard mash like "asdfgh", "qwerty12"
        if alpha_only and len(set(alpha_only)) <= 2 and len(alpha_only) >= 3:
            return True
    return False


def _read_local_steam_title(appid: str, *, steam_root: Path | None = None) -> str | None:
    """Resolve an official game title offline from local Steam ``appmanifest`` or ``UserGameStatsSchema``."""
    aid = str(appid).strip()
    if not aid.isdigit():
        return None
    if steam_root is None and "PYTEST_CURRENT_TEST" in os.environ:
        return None
    for lib in steam_library_paths(steam_root):
        acf = lib / "steamapps" / f"appmanifest_{aid}.acf"
        if acf.is_file():
            try:
                parsed = parse_vdf(acf.read_text(encoding="utf-8", errors="replace"))
                state = parsed.get("appstate", {})
                if isinstance(state, dict):
                    name = str(state.get("name") or "").strip()
                    if name:
                        return name
            except OSError:
                pass
    # Also check local Steam UserGameStatsSchema_<appid>.bin ("gamename")
    try:
        from .steam_local import _find_stats_dir, parse_binary_vdf

        sdir = _find_stats_dir(steam_root)
        if sdir is not None:
            schema_bin = sdir / f"UserGameStatsSchema_{aid}.bin"
            if schema_bin.is_file():
                parsed_bin = parse_binary_vdf(schema_bin.read_bytes())
                top = (
                    parsed_bin.get(aid)
                    if isinstance(parsed_bin.get(aid), dict)
                    else (next(iter(parsed_bin.values())) if parsed_bin else None)
                )
                if isinstance(top, dict):
                    gname = str(top.get("gamename") or top.get("name") or "").strip()
                    if gname and not gname.isdigit():
                        return gname
    except Exception:
        pass
    return None


def _infer_engine_title(game_dir: Path | None, primary_exe: Path | None = None) -> tuple[str, str] | None:
    """Infer a folder-name-independent title from Unity ``*_Data``, Unreal ``*-Win64-Shipping``, or Xbox config."""
    if game_dir is not None:
        # 1. Xbox / GDK MicrosoftGame.config
        for cfg in (game_dir / "MicrosoftGame.config", game_dir / "Content" / "MicrosoftGame.config"):
            if cfg.is_file():
                try:
                    root_xml = ET.fromstring(cfg.read_text(encoding="utf-8-sig", errors="replace"))
                    vis = root_xml.find(".//ShellVisuals")
                    if vis is not None:
                        dname = (vis.attrib.get("DefaultDisplayName") or "").strip()
                        if dname and not dname.lower().startswith("ms-resource:"):
                            return dname, "xbox_config"
                except (OSError, ET.ParseError):
                    pass

        # 2. Unity `<GameName>_Data` folder (at root or 1 level inside a zip wrapper)
        search_dirs = [game_dir]
        try:
            for ch in sorted(game_dir.iterdir(), key=lambda p: p.name.lower())[:12]:
                if ch.is_dir() and not ch.name.startswith("."):
                    search_dirs.append(ch)
        except OSError:
            pass
        for d in search_dirs:
            try:
                for ent in sorted(d.iterdir(), key=lambda p: p.name.lower()):
                    if ent.is_dir() and ent.name.lower().endswith("_data") and len(ent.name) > 5:
                        raw_stem = ent.name[:-5].strip(" ._-")
                        cleaned = _humanize_camel_name(raw_stem)
                        if cleaned and _alnum_fold(cleaned) not in _GENERIC_ENGINE_DIR_NAMES and len(_alnum_fold(cleaned)) >= 3:
                            return cleaned, "unity_data"
            except OSError:
                continue

    # 3. Unreal `<Project>-Win64-Shipping.exe`
    if primary_exe is not None:
        low_name = primary_exe.name.lower()
        if "shipping" in low_name and primary_exe.suffix.lower() == ".exe":
            cleaned = _humanize_camel_name(primary_exe.stem)
            fold = _alnum_fold(cleaned)
            if cleaned and len(fold) >= 4 and fold not in _GENERIC_ENGINE_DIR_NAMES and fold not in _GENERIC_EXE_STEMS:
                return cleaned, "unreal_shipping"
    return None


def clean_folder_title(name: str) -> str:
    """Clean version suffixes and dotted release names conservatively."""
    clean = name.strip()
    prev = None
    while prev != clean:
        prev = clean
        clean = _VERSION_TAIL.sub("", clean).strip(" ._-")
    if " " not in clean and clean.count(".") >= 1:
        parts = clean.split(".")
        # Preserve acronyms like "R.E.P.O" where every segment is 1-2 chars.
        if any(len(p) > 2 for p in parts):
            clean = " ".join(p for p in parts if p)
    return clean or name.strip()


def resolve_title(
    exe_path: Path | None,
    *,
    manifest_title: str | None = None,
    top_folder_name: str | None = None,
    game_dir: Path | None = None,
    steam_appid: str | None = None,
    steam_root: Path | None = None,
    pe_reader=read_pe_version_strings,
) -> tuple[str, str]:
    """Resolve a human-readable game title without network calls."""
    if manifest_title and manifest_title.strip():
        return manifest_title.strip(), "manifest"

    if steam_appid:
        local_steam_name = _read_local_steam_title(steam_appid, steam_root=steam_root)
        if local_steam_name:
            return local_steam_name, "steam_local"

    if exe_path is not None:
        cat = KNOWN_CATALOG.get(exe_path.name.lower())
        if cat:
            return cat, "catalog"

    clean_folder = clean_folder_title(top_folder_name) if top_folder_name else None
    folder_is_random = looks_like_random_or_generic_folder(clean_folder)

    if exe_path is not None:
        pe = pe_reader(exe_path)
        for field_name in ("ProductName", "FileDescription"):
            val = pe.get(field_name)
            if is_usable_pe_title(val):
                # Prefer a spaced folder name ONLY when it is the spaced form of the same title
                if (
                    clean_folder
                    and not folder_is_random
                    and " " not in val
                    and " " in clean_folder
                    and _alnum_fold(clean_folder) == _alnum_fold(val)
                ):
                    break
                if folder_is_random and " " not in val:
                    return _humanize_camel_name(val), f"pe:{field_name}"
                return val, f"pe:{field_name}"

    engine_hit = _infer_engine_title(game_dir, exe_path)
    if engine_hit is not None:
        eng_title, eng_src = engine_hit
        # Only let Unity *_Data / Unreal shipping override when the folder name is missing or
        # random/generic (real folder names like "Welcome to the Game II" beat slugs like "WTTG2_Data").
        # Xbox MicrosoftGame.config DefaultDisplayName is an official manifest title so it always wins.
        if folder_is_random or not clean_folder or eng_src == "xbox_config":
            return eng_title, eng_src

    if folder_is_random and exe_path is not None:
        cand_exe = _humanize_camel_name(exe_path.stem)
        fold_exe = _alnum_fold(cand_exe)
        if cand_exe and len(fold_exe) >= 3 and fold_exe not in _GENERIC_EXE_STEMS:
            return cand_exe, "exe_stem"

    if clean_folder:
        return clean_folder, "top_folder"

    if exe_path is not None:
        return _humanize_camel_name(exe_path.stem), "exe_stem"
    return "Unknown Game", "unknown"


# -- Launcher & folder scanners -----------------------------------------------


def find_steam_root() -> Path | None:
    if sys.platform == "win32":
        import winreg

        for hive, subkey, valname in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    p = Path(winreg.QueryValueEx(key, valname)[0])
                    if p.is_dir():
                        return p
            except OSError:
                continue
    for fallback in (Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")):
        if fallback.is_dir():
            return fallback
    return None


def find_local_steam_id(steam_root: Path | None = None) -> str | None:
    """Read the most-recently logged-in 64-bit Steam ID from local ``loginusers.vdf``."""
    root = steam_root or find_steam_root()
    if root is None:
        return None
    vdf_path = root / "config" / "loginusers.vdf"
    if not vdf_path.is_file():
        return None
    try:
        parsed = parse_vdf(vdf_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    users = parsed.get("users")
    if not isinstance(users, dict):
        return None
    fallback: str | None = None
    for sid, info in users.items():
        if not str(sid).isdigit():
            continue
        if fallback is None:
            fallback = str(sid)
        if isinstance(info, dict) and str(info.get("mostrecent") or "") == "1":
            return str(sid)
    return fallback


def steam_library_paths(steam_root: Path | None = None) -> list[Path]:
    root = steam_root or find_steam_root()
    if root is None or not root.is_dir():
        return []
    libs: list[Path] = [root]
    seen = {normalize_path(str(root))}
    vdf_path = root / "steamapps" / "libraryfolders.vdf"
    if vdf_path.is_file():
        parsed = parse_vdf(vdf_path.read_text(encoding="utf-8", errors="replace"))
        lf = parsed.get("libraryfolders", {})
        if isinstance(lf, dict):
            for entry in lf.values():
                if isinstance(entry, dict) and "path" in entry:
                    p = Path(entry["path"])
                    key = normalize_path(str(p))
                    if p.is_dir() and key not in seen:
                        seen.add(key)
                        libs.append(p)
    return libs


def scan_steam(steam_root: Path | None = None, *, pe_reader=read_pe_version_strings) -> ScanResult:
    result = ScanResult()
    seen_appids: set[str] = set()
    for lib in steam_library_paths(steam_root):
        steamapps = lib / "steamapps"
        if not steamapps.is_dir():
            continue
        for acf in sorted(steamapps.glob("appmanifest_*.acf")):
            try:
                parsed = parse_vdf(acf.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            state = parsed.get("appstate", {})
            if not isinstance(state, dict):
                continue
            appid = str(state.get("appid") or "").strip()
            name = str(state.get("name") or "").strip()
            installdir = str(state.get("installdir") or "").strip()
            if not name or not installdir:
                continue
            game_dir = steamapps / "common" / installdir
            if is_non_game_app(name, steam_appid=appid):
                result.skipped.append(SkippedEntry(name, game_dir, "non-game Steam utility/redist"))
                continue
            if appid and appid in seen_appids:
                result.skipped.append(SkippedEntry(name, game_dir, f"duplicate Steam appid {appid}"))
                continue
            if appid:
                seen_appids.add(appid)
            if not game_dir.is_dir():
                result.skipped.append(SkippedEntry(name, game_dir, "install folder missing"))
                continue
            exes, _ = find_exes(game_dir)
            primary = exes[0] if exes else None
            title, src = resolve_title(primary, manifest_title=name, pe_reader=pe_reader)
            result.games.append(
                DiscoveredGame(
                    title=title,
                    title_source=src,
                    launcher="Steam",
                    install_dir=game_dir,
                    primary_exe=primary,
                    candidate_exes=tuple(exes[:6]),
                    steam_appid=appid or None,
                )
            )
    return result


def find_epic_v2_dir() -> Path | None:
    """Locate the Epic Games Launcher v2 (``com.epicgames.eglv2``) data directory."""
    if sys.platform == "win32":
        import winreg

        for hive, subkey in (
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Epic Games\EpicGamesLauncher"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Epic Games\EpicGamesLauncher"),
        ):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    p = Path(str(winreg.QueryValueEx(key, "AppDataPath")[0]))
                    if p.is_dir() and (p / "installations.jsonl").is_file():
                        return p
            except OSError:
                continue
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        fallback = Path(local_app) / "com.epicgames.eglv2"
        if (fallback / "installations.jsonl").is_file():
            return fallback
    return None


def _load_epic_v2_catalog_titles(eglv2_dir: Path) -> dict[str, str]:
    """Read ``itemId -> official title`` from Epic v2's local ``catalog-cache.json``."""
    cache_file = eglv2_dir / "cache" / "prod" / "catalog-cache.json"
    if not cache_file.is_file():
        return {}
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, dict):
        return {}
    titles: dict[str, str] = {}
    for item_id, entry in items.items():
        if not isinstance(entry, dict):
            continue
        inner = entry.get("item") if isinstance(entry.get("item"), dict) else entry
        title = inner.get("title")
        if isinstance(title, str) and title.strip():
            titles[str(item_id)] = title.strip()
    return titles


def _append_epic_entry(
    result: ScanResult,
    seen_dirs: set[str],
    *,
    name: str,
    game_dir: Path,
    launch: str | None,
    pe_reader,
) -> None:
    norm_dir = normalize_path(str(game_dir))
    if norm_dir in seen_dirs:
        return
    if not game_dir.is_dir():
        result.skipped.append(SkippedEntry(name, game_dir, "install folder missing"))
        return
    seen_dirs.add(norm_dir)
    exes, _ = find_exes(game_dir)
    primary: Path | None = (game_dir / launch) if launch else None
    if primary is not None and not primary.is_file():
        primary = exes[0] if exes else None
    elif primary is None and exes:
        primary = exes[0]
    title, src = resolve_title(primary, manifest_title=name, pe_reader=pe_reader)
    cand = [primary] if primary else []
    for e in exes:
        if e not in cand:
            cand.append(e)
    result.games.append(
        DiscoveredGame(
            title=title,
            title_source=src,
            launcher="Epic",
            install_dir=game_dir,
            primary_exe=primary,
            candidate_exes=tuple(cand[:6]),
        )
    )


def scan_epic(
    manifests_dir: Path | None = None,
    *,
    eglv2_dir: Path | None = None,
    pe_reader=read_pe_version_strings,
) -> ScanResult:
    """Scan installed Epic Games from both legacy v1 ``.item`` manifests and v2 ``installations.jsonl``."""
    result = ScanResult()
    seen_dirs: set[str] = set()

    # 1. Legacy Epic Games Launcher v1 manifests (*.item)
    v1_target = manifests_dir if manifests_dir is not None else (
        None if eglv2_dir is not None else Path(r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests")
    )
    if v1_target is not None and v1_target.is_dir():
        for item in sorted(v1_target.glob("*.item")):
            try:
                data = json.loads(item.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            name = data.get("DisplayName")
            loc = data.get("InstallLocation")
            launch = data.get("LaunchExecutable")
            if not name or not loc:
                continue
            _append_epic_entry(
                result,
                seen_dirs,
                name=str(name),
                game_dir=Path(loc),
                launch=str(launch) if launch else None,
                pe_reader=pe_reader,
            )

    # 2. Modern Epic Games Launcher v2 (com.epicgames.eglv2/installations.jsonl)
    v2_target = eglv2_dir if eglv2_dir is not None else (
        None if manifests_dir is not None else find_epic_v2_dir()
    )
    if v2_target is not None:
        jsonl = v2_target / "installations.jsonl"
        if jsonl.is_file():
            latest: dict[str, dict] = {}
            try:
                lines = jsonl.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            for raw in lines:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict) or "installationId" not in obj:
                    continue
                inst_id = str(obj["installationId"])
                if obj.get("removed") or obj.get("deleted") or obj.get("uninstalled"):
                    latest.pop(inst_id, None)
                else:
                    latest[inst_id] = obj
            titles_by_item = _load_epic_v2_catalog_titles(v2_target)
            for entry in latest.values():
                loc = entry.get("dir")
                if not isinstance(loc, str) or not loc.strip():
                    continue
                item_id = str(entry.get("itemId") or "")
                artifact = str(entry.get("artifactId") or "").strip()
                game_dir = Path(loc)
                name = titles_by_item.get(item_id) or artifact or game_dir.name
                launch = entry.get("launchExecutable")
                _append_epic_entry(
                    result,
                    seen_dirs,
                    name=name,
                    game_dir=game_dir,
                    launch=str(launch) if isinstance(launch, str) and launch.strip() else None,
                    pe_reader=pe_reader,
                )

    return result


def _default_xbox_roots() -> list[Path]:
    return _mounted_drive_subfolders("XboxGames")


def _parse_microsoft_game_config(cfg_path: Path) -> tuple[str | None, str | None, str | None]:
    """Extract ``(display_name, title_id, launch_exe)`` from ``MicrosoftGame.config``."""
    try:
        raw = cfg_path.read_text(encoding="utf-8-sig", errors="replace")
        # Guard against XML entity expansion / huge manifests
        if len(raw) > 512 * 1024 or "<!ENTITY" in raw.upper():
            return None, None, None
        root = ET.fromstring(raw)
    except (OSError, ET.ParseError):
        return None, None, None

    def _local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    display_name: str | None = None
    title_id: str | None = None
    launch_exe: str | None = None

    for elem in root.iter():
        lname = _local(elem.tag)
        if lname == "ShellVisuals" and not display_name:
            val = (elem.attrib.get("DefaultDisplayName") or "").strip()
            if val and not val.startswith("ms-resource:"):
                display_name = val
        elif lname == "TitleId" and not title_id and elem.text:
            val = elem.text.strip()
            if val:
                title_id = val
        elif lname == "Executable" and not launch_exe:
            val = (elem.attrib.get("Name") or "").strip()
            if val and val.lower().endswith(".exe"):
                launch_exe = val
    return display_name, title_id, launch_exe


def scan_xbox(
    roots: Sequence[Path] | None = None, *, pe_reader=read_pe_version_strings
) -> ScanResult:
    """Scan local Xbox App / PC Game Pass ``XboxGames`` folders via ``MicrosoftGame.config``."""
    targets = list(roots) if roots is not None else _default_xbox_roots()
    result = ScanResult()
    seen_dirs: set[str] = set()
    for root in targets:
        try:
            if not root.is_dir():
                continue
            subs = sorted(root.iterdir())
        except OSError:
            continue
        for sub in subs:
            try:
                if not sub.is_dir():
                    continue
                cfg = sub / "Content" / "MicrosoftGame.config"
                content_dir = sub / "Content"
                if not cfg.is_file():
                    cfg = sub / "MicrosoftGame.config"
                    content_dir = sub
                if not cfg.is_file():
                    continue
            except OSError:
                continue
            norm = normalize_path(str(sub))
            if norm in seen_dirs:
                continue
            seen_dirs.add(norm)
            display_name, title_id, launch_exe = _parse_microsoft_game_config(cfg)
            exes, _ = find_exes(content_dir)
            primary: Path | None = (content_dir / launch_exe) if launch_exe else None
            if primary is not None and not primary.is_file():
                primary = exes[0] if exes else None
            elif primary is None and exes:
                primary = exes[0]
            title, src = resolve_title(
                primary,
                manifest_title=display_name,
                top_folder_name=sub.name,
                pe_reader=pe_reader,
            )
            if is_non_game_app(title, exe_name=primary.name if primary else None):
                result.skipped.append(SkippedEntry(title, sub, "non-game app / launcher"))
                continue
            cand = [primary] if primary else []
            for e in exes:
                if e not in cand:
                    cand.append(e)
            result.games.append(
                DiscoveredGame(
                    title=title,
                    title_source=src,
                    launcher="Xbox",
                    install_dir=sub,
                    primary_exe=primary,
                    candidate_exes=tuple(cand[:6]),
                    xbox_title_id=title_id,
                )
            )
    return result


def _mounted_drive_subfolders(*rel_paths: str) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        for rel in rel_paths:
            cand = Path(f"{ch}:\\{rel}")
            try:
                if not cand.is_dir():
                    continue
                key = str(cand.resolve()).casefold()
            except OSError:
                continue
            if key not in seen:
                seen.add(key)
                found.append(cand)
    return found


def _iter_windows_uninstall_entries() -> list[tuple[str, str, str, str]]:
    """Return ``[(subkey, display_name, publisher, install_location)]`` from Windows Uninstall keys."""
    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError:
        return []
    entries: list[tuple[str, str, str, str]] = []
    hives = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, reg_path in hives:
        try:
            with winreg.OpenKey(hive, reg_path) as k:
                idx = 0
                while True:
                    try:
                        sub = winreg.EnumKey(k, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(k, sub) as sk:
                            dn = str(winreg.QueryValueEx(sk, "DisplayName")[0]).strip()
                            try:
                                pub = str(winreg.QueryValueEx(sk, "Publisher")[0]).strip()
                            except OSError:
                                pub = ""
                            try:
                                loc = str(winreg.QueryValueEx(sk, "InstallLocation")[0]).strip()
                            except OSError:
                                loc = ""
                            if dn:
                                entries.append((sub, dn, pub, loc))
                    except OSError:
                        continue
        except OSError:
            continue
    return entries


def _append_launcher_game(
    result: ScanResult,
    seen_dirs: set[str],
    *,
    launcher: str,
    game_dir: Path,
    manifest_title: str | None = None,
    pe_reader=read_pe_version_strings,
    require_exe: bool = True,
) -> None:
    try:
        if not game_dir.is_dir():
            return
    except OSError:
        return
    norm = normalize_path(str(game_dir))
    if norm in seen_dirs:
        return
    seen_dirs.add(norm)

    exes, ignored = find_exes(game_dir)
    if require_exe and not exes:
        reason = f"only ignored exes: {ignored}" if ignored else "no .exe files found"
        result.skipped.append(SkippedEntry(manifest_title or game_dir.name, game_dir, reason))
        return
    primary = exes[0] if exes else None
    # Prefer rich PE title if manifest_title is a short acronym (e.g. "AFOP" -> "Avatar: Frontiers of Pandora")
    effective_manifest = manifest_title
    if effective_manifest and len(effective_manifest) <= 5 and effective_manifest.isupper() and primary is not None:
        pe_title, pe_src = resolve_title(primary, manifest_title=None, top_folder_name=game_dir.name, pe_reader=pe_reader)
        if pe_src == "pe_metadata" and len(pe_title) > len(effective_manifest):
            effective_manifest = pe_title
    title, src = resolve_title(
        primary,
        manifest_title=effective_manifest,
        top_folder_name=game_dir.name,
        pe_reader=pe_reader,
    )
    if is_non_game_app(title, exe_name=primary.name if primary else None):
        result.skipped.append(SkippedEntry(title, game_dir, "non-game app / launcher"))
        return
    result.games.append(
        DiscoveredGame(
            title=title,
            title_source=src,
            launcher=launcher,
            install_dir=game_dir,
            primary_exe=primary,
            candidate_exes=tuple(exes[:6]),
        )
    )


def scan_ubisoft(
    roots: Sequence[Path] | None = None,
    *,
    include_registry: bool = True,
    pe_reader=read_pe_version_strings,
) -> ScanResult:
    """Scan Ubisoft Connect installations via Windows Registry and ``Ubisoft Games`` folders."""
    result = ScanResult()
    seen_dirs: set[str] = set()

    if include_registry and sys.platform == "win32":
        titles_by_id: dict[str, str] = {}
        for sub, dn, _pub, loc in _iter_windows_uninstall_entries():
            if sub.startswith("Uplay Install "):
                uid = sub[len("Uplay Install ") :].strip()
                if uid:
                    titles_by_id[uid] = dn
                if loc:
                    _append_launcher_game(
                        result,
                        seen_dirs,
                        launcher="Ubisoft",
                        game_dir=Path(loc),
                        manifest_title=dn,
                        pe_reader=pe_reader,
                    )
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Ubisoft\Launcher\Installs") as k:
                idx = 0
                while True:
                    try:
                        uid = winreg.EnumKey(k, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(k, uid) as sk:
                            loc = str(winreg.QueryValueEx(sk, "InstallDir")[0]).strip()
                    except OSError:
                        continue
                    if loc:
                        _append_launcher_game(
                            result,
                            seen_dirs,
                            launcher="Ubisoft",
                            game_dir=Path(loc),
                            manifest_title=titles_by_id.get(uid),
                            pe_reader=pe_reader,
                        )
        except OSError:
            pass

    targets = (
        list(roots)
        if roots is not None
        else _mounted_drive_subfolders(
            "Ubisoft Games",
            r"Program Files (x86)\Ubisoft\Ubisoft Game Launcher\games",
        )
    )
    for root in targets:
        try:
            if not root.is_dir():
                continue
            subs = sorted(root.iterdir())
        except OSError:
            continue
        for sub in subs:
            try:
                is_d = sub.is_dir()
            except OSError:
                continue
            if is_d:
                _append_launcher_game(
                    result, seen_dirs, launcher="Ubisoft", game_dir=sub, pe_reader=pe_reader
                )
    return result


def scan_battlenet(
    roots: Sequence[Path] | None = None,
    *,
    include_registry: bool = True,
    pe_reader=read_pe_version_strings,
) -> ScanResult:
    """Scan Battle.net installations via Windows Uninstall Registry and ``Battle.net`` folders."""
    result = ScanResult()
    seen_dirs: set[str] = set()

    if include_registry and sys.platform == "win32":
        for sub, dn, pub, loc in _iter_windows_uninstall_entries():
            if not loc:
                continue
            low_dn = dn.lower()
            low_sub = sub.lower()
            if low_dn in ("battle.net", "battle.net launcher") or low_sub == "battle.net":
                continue
            if "blizzard" in pub.lower() or "battle.net" in loc.lower():
                _append_launcher_game(
                    result,
                    seen_dirs,
                    launcher="Battle.net",
                    game_dir=Path(loc),
                    manifest_title=dn,
                    pe_reader=pe_reader,
                )

    targets = list(roots) if roots is not None else _mounted_drive_subfolders("Battle.net")
    for root in targets:
        try:
            if not root.is_dir():
                continue
            subs = sorted(root.iterdir())
        except OSError:
            continue
        for sub in subs:
            try:
                if not sub.is_dir():
                    continue
            except OSError:
                continue
            if sub.name.lower().startswith("battle.net") or sub.name.startswith("."):
                continue
            _append_launcher_game(
                result, seen_dirs, launcher="Battle.net", game_dir=sub, pe_reader=pe_reader
            )
    return result


def scan_gog(
    roots: Sequence[Path] | None = None,
    *,
    include_registry: bool = True,
    pe_reader=read_pe_version_strings,
) -> ScanResult:
    """Scan GOG Galaxy / offline GOG installations via Windows Registry and ``GOG`` folders."""
    result = ScanResult()
    seen_dirs: set[str] = set()

    if include_registry and sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\GOG.com\Games") as k:
                idx = 0
                while True:
                    try:
                        gid_key = winreg.EnumKey(k, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(k, gid_key) as sk:
                            gname = str(winreg.QueryValueEx(sk, "gameName")[0]).strip()
                            gpath = str(winreg.QueryValueEx(sk, "path")[0]).strip()
                    except OSError:
                        continue
                    if gpath:
                        _append_launcher_game(
                            result,
                            seen_dirs,
                            launcher="GOG",
                            game_dir=Path(gpath),
                            manifest_title=gname or None,
                            pe_reader=pe_reader,
                        )
        except OSError:
            pass

    targets = (
        list(roots)
        if roots is not None
        else _mounted_drive_subfolders(
            "GOG Games",
            "GOG Galaxy",
            r"GOG Galaxy\Games",
            r"Program Files (x86)\GOG Galaxy\Games",
        )
    )
    for root in targets:
        if not root.is_dir():
            continue
        for sub in sorted(root.iterdir()):
            if not sub.is_dir():
                continue
            if sub.name.lower() in ("games", "plugins", "webcache", "redist", "notifications"):
                continue
            _append_launcher_game(
                result, seen_dirs, launcher="GOG", game_dir=sub, pe_reader=pe_reader
            )
    return result


def scan_riot(
    installs_json: Path | None = None,
    *,
    include_registry: bool = True,
    pe_reader=read_pe_version_strings,
) -> ScanResult:
    """Scan Riot Games installations via ``RiotClientInstalls.json`` and Uninstall Registry."""
    result = ScanResult()
    seen_dirs: set[str] = set()

    if include_registry and sys.platform == "win32":
        for sub, dn, _pub, loc in _iter_windows_uninstall_entries():
            if not sub.startswith("Riot Game ") or not loc:
                continue
            low = dn.lower()
            if "riot client" in low or "vanguard" in low or "repair tool" in low:
                continue
            _append_launcher_game(
                result,
                seen_dirs,
                launcher="Riot",
                game_dir=Path(loc),
                manifest_title=dn,
                pe_reader=pe_reader,
            )

    rc_path = installs_json
    if rc_path is None:
        pd = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
        rc_path = Path(pd) / "Riot Games" / "RiotClientInstalls.json"
    if rc_path.is_file():
        try:
            doc = json.loads(rc_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            doc = {}
        assoc = doc.get("associated_client") if isinstance(doc, dict) else None
        if isinstance(assoc, dict):
            for raw_dir in assoc:
                gdir = Path(str(raw_dir).strip())
                # e.g. ".../Riot Games/VALORANT/live/" -> folder title is parent name "VALORANT"
                title_hint = gdir.parent.name if gdir.name.lower() in ("live", "pbe") else gdir.name
                _append_launcher_game(
                    result,
                    seen_dirs,
                    launcher="Riot",
                    game_dir=gdir,
                    manifest_title=title_hint,
                    pe_reader=pe_reader,
                )
    return result


def _read_gog_title(game_dir: Path) -> str | None:
    for info in sorted(game_dir.glob("goggame-*.info")):
        try:
            data = json.loads(info.read_text(encoding="utf-8", errors="replace"))
            name = data.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
        except (OSError, json.JSONDecodeError):
            continue
    return None


_INI_REAL_APPID_RE = re.compile(r"^\s*realappid\s*=\s*(\d{2,10})\s*$", re.IGNORECASE | re.MULTILINE)
_INI_APPID_RE = re.compile(r"^\s*appid\s*=\s*(\d{2,10})\s*$", re.IGNORECASE | re.MULTILINE)
_SPACEWAR_APPID = "480"
_APPID_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "content",
        "movies",
        "movie",
        "video",
        "videos",
        "audio",
        "sound",
        "sounds",
        "music",
        "textures",
        "meshes",
        "models",
        "shaders",
        "paks",
        "pak",
        "assets",
        "resources",
        "localization",
        "locales",
        "logs",
        "crashdumps",
        "__pycache__",
        ".git",
    }
)


def _valid_local_appid(raw: str) -> str | None:
    clean = raw.strip()
    if clean.isdigit() and 2 <= len(clean) <= 10 and clean != _SPACEWAR_APPID:
        return clean
    return None


def _read_appid_from_txt(path: Path) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > 64:
            return None
        raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    return _valid_local_appid(raw)


def _read_appid_from_ini(path: Path) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > 32 * 1024:
            return None
        text = path.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return None
    # Prefer RealAppId= when present (co-op wrappers often set AppId=480 alongside RealAppId=<actual>)
    for rx in (_INI_REAL_APPID_RE, _INI_APPID_RE):
        m = rx.search(text)
        if m:
            aid = _valid_local_appid(m.group(1))
            if aid:
                return aid
    return None


def _read_local_steam_appid(game_dir: Path, primary_exe: Path | None = None) -> str | None:
    """Read a numeric Steam AppID from local ``steam_appid.txt`` or ``(Real)AppId=`` in small ``.ini`` files.

    Strictly read-only, 100% offline, and O(1)-fast per game (no deep tree walks).
    Checks the root folder, immediate child folders (for nested archive layouts),
    the game's executable folder, Unity ``*_Data/Plugins(/x86_64)``, Unreal
    ``<Project>/Binaries/Win64/``, and ``steam_settings/``. Ignores Spacewar (``480``).
    """
    probe_dirs: list[Path] = []
    seen: set[str] = set()

    def _add_dir(p: Path) -> None:
        try:
            if not p.is_dir():
                return
            k = str(p.resolve()).casefold()
        except OSError:
            return
        if k not in seen:
            seen.add(k)
            probe_dirs.append(p)

    _add_dir(game_dir)
    if primary_exe is not None:
        _add_dir(primary_exe.parent)
        if primary_exe.parent.parent != game_dir and str(primary_exe.parent.parent).casefold().startswith(
            str(game_dir).casefold()
        ):
            _add_dir(primary_exe.parent.parent)

    for sub in ("Game", "bin", "Bin", "x64", "Win64", "Retail", "Binaries/Win64", "Engine/Binaries/Win64"):
        _add_dir(game_dir / sub)

    def _add_ue_steamworks(base: Path) -> None:
        sw = base / "Engine" / "Binaries" / "ThirdParty" / "Steamworks"
        try:
            if not sw.is_dir():
                return
            for ver in sorted(sw.iterdir(), key=lambda p: p.name.lower())[:10]:
                if ver.is_dir():
                    _add_dir(ver / "Win64")
                    _add_dir(ver / "Win32")
        except OSError:
            pass

    _add_ue_steamworks(game_dir)

    # Depth-1 child folders (catches Games/<Title>/<Title>/, Unity *_Data/Plugins, Unreal <Project>/Binaries/Win64)
    child_dirs: list[Path] = []
    try:
        for child in sorted(game_dir.iterdir(), key=lambda p: p.name.lower())[:25]:
            if child.is_dir() and not child.name.startswith(".") and child.name.lower() not in _APPID_SKIP_DIRS:
                child_dirs.append(child)
    except OSError:
        pass
    for child in child_dirs:
        _add_dir(child)
        _add_dir(child / "Binaries" / "Win64")
        _add_ue_steamworks(child)
        if child.name.lower().endswith("_data"):
            _add_dir(child / "Plugins")
            _add_dir(child / "Plugins" / "x86_64")
        else:
            # Check Unity *_Data/Plugins inside nested archive folder (e.g. Cuphead/Cuphead/Cuphead_Data/Plugins)
            try:
                for gc in sorted(child.iterdir(), key=lambda p: p.name.lower())[:12]:
                    if gc.is_dir():
                        low_gc = gc.name.lower()
                        if low_gc.endswith("_data"):
                            _add_dir(gc / "Plugins")
                            _add_dir(gc / "Plugins" / "x86_64")
                        elif low_gc in ("game", "binaries", "bin", "x64"):
                            _add_dir(gc)
                            _add_dir(gc / "Win64")
            except OSError:
                pass

    # Also check steam_settings/ next to each candidate dir
    for d in list(probe_dirs):
        _add_dir(d / "steam_settings")

    # 1. Prefer exact steam_appid.txt anywhere in probe_dirs
    for d in probe_dirs:
        aid = _read_appid_from_txt(d / "steam_appid.txt")
        if aid:
            return aid

    # 2. Fallback: small .ini / .cfg files (<= 32 KiB) containing RealAppId= or AppId=
    for d in probe_dirs:
        try:
            ini_files = [
                ent
                for ent in sorted(d.iterdir(), key=lambda p: p.name.lower())
                if ent.name.lower().endswith((".ini", ".cfg")) and ent.is_file()
            ][:16]
        except OSError:
            continue
        for ent in ini_files:
            aid = _read_appid_from_ini(ent)
            if aid:
                return aid
    return None


def scan_common_game_folders(
    roots: Sequence[Path] | None = None, *, pe_reader=read_pe_version_strings
) -> ScanResult:
    """Auto-scan common top-level & depth-2 standalone game directories across mounted Windows drives."""
    if roots is not None:
        targets = list(roots)
    else:
        targets = _mounted_drive_subfolders(
            "Games",
            "PC Games",
            "My Games",
            "Installed Games",
            r"HoYoPlay\games",
            r"Program Files\HoYoPlay\games",
            "EA Games",
            r"Program Files\EA Games",
            "Epic Games",
            "GOG Games",
        )
        # Also check 1 level deep (e.g. D:\New folder\Games) on mounted drives (skips OS/system folders)
        seen_t = {normalize_path(str(p)) for p in targets}
        skip_top = {
            "windows",
            "program files",
            "program files (x86)",
            "programdata",
            "users",
            "$recycle.bin",
            "system volume information",
            "recovery",
            "perflogs",
            "msocache",
        }
        for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            drive = Path(f"{ch}:\\")
            try:
                if not drive.is_dir():
                    continue
                top_dirs = [p for p in drive.iterdir() if p.is_dir()]
            except OSError:
                continue
            for td in top_dirs:
                if td.name.lower() in skip_top or td.name.startswith((".", "$")):
                    continue
                for sub_name in ("Games", "PC Games"):
                    cand = td / sub_name
                    try:
                        if not cand.is_dir():
                            continue
                        nk = normalize_path(str(cand.resolve()))
                    except OSError:
                        continue
                    if nk not in seen_t:
                        seen_t.add(nk)
                        targets.append(cand)
    combined = ScanResult()
    seen_dirs: set[str] = set()
    for root in targets:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        r = scan_folder(root, label="PC Folder", pe_reader=pe_reader)
        for g in r.games:
            key = normalize_path(str(g.install_dir))
            if key not in seen_dirs:
                seen_dirs.add(key)
                combined.games.append(g)
        combined.skipped.extend(r.skipped)
    return combined


def _looks_like_single_game_dir(root: Path) -> bool:
    """Return True if ``root`` itself is a single game install folder (rather than a parent folder of games)."""
    try:
        entries = list(root.iterdir())
    except OSError:
        return False
    direct_files = {p.name.lower() for p in entries if p.is_file()}
    direct_dirs = {p.name.lower() for p in entries if p.is_dir()}
    # Strong single-game indicators
    if "steam_appid.txt" in direct_files or "unityplayer.dll" in direct_files:
        return True
    if any(d.endswith("_data") for d in direct_dirs) and any(f.endswith(".exe") for f in direct_files):
        return True
    if ("engine" in direct_dirs and any(f.endswith(".exe") for f in direct_files)):
        return True
    # Direct non-ignored game executable right inside the picked folder
    for p in entries:
        if p.is_file() and p.suffix.lower() == ".exe":
            if not is_ignored_exe(p):
                return True
    return False


_SKIP_PARENT_SCAN_DIRS = frozenset(
    {
        "_commonredist",
        "redist",
        "_redist",
        "directx",
        "steamworks shared",
        "system volume information",
        "$recycle.bin",
    }
)


_ENGINE_SUBDIR_NAMES = frozenset(
    {
        "engine",
        "binaries",
        "bin",
        "x64",
        "x86",
        "win64",
        "win32",
        "windows",
        "windowsnoeditor",
        "windowsclient",
        "windowsserver",
        "content",
        "data",
        "assets",
        "game",
        "retail",
        "release",
        "redist",
        "_redist",
        "_commonredist",
        "directx",
        "steam_settings",
        "steamdata",
        "saves",
        "save",
        "logs",
        "plugins",
        "mods",
        "dlc",
        "movies",
        "audio",
        "sound",
    }
)


def _dir_has_any_game_exe(folder: Path) -> bool:
    exes, _ = find_exes(folder, max_depth=3)
    return bool(exes)


def _register_game_candidate(
    result: ScanResult,
    game_dir: Path,
    *,
    title_folder_hint: str,
    label: str,
    pe_reader,
) -> None:
    exes, ignored = find_exes(game_dir)
    if not exes:
        reason = (
            f"only ignored exes: {[p.name for p in ignored[:5]]}"
            if ignored
            else "no .exe files found"
        )
        result.skipped.append(SkippedEntry(game_dir.name, game_dir, reason))
        return
    primary = exes[0]
    gog_title = _read_gog_title(game_dir)
    local_appid = _read_local_steam_appid(game_dir, primary)
    title, src = resolve_title(
        primary,
        manifest_title=gog_title,
        top_folder_name=title_folder_hint,
        game_dir=game_dir,
        steam_appid=local_appid,
        pe_reader=pe_reader,
    )
    if is_non_game_app(title, exe_name=primary.name, steam_appid=local_appid):
        result.skipped.append(SkippedEntry(title, game_dir, "non-game app / launcher"))
        return
    result.games.append(
        DiscoveredGame(
            title=title,
            title_source=src,
            launcher="GOG" if gog_title else label,
            install_dir=game_dir,
            primary_exe=primary,
            candidate_exes=tuple(exes[:6]),
            steam_appid=local_appid,
        )
    )


def _scan_subfolder_entry(
    sub: Path,
    result: ScanResult,
    *,
    label: str,
    pe_reader,
    depth: int = 0,
) -> None:
    """Classify ``sub`` as a single game, a zip wrapper around 1 game, or a category folder of 2+ games."""
    if _looks_like_single_game_dir(sub):
        _register_game_candidate(result, sub, title_folder_hint=sub.name, label=label, pe_reader=pe_reader)
        return

    if depth < 2:
        try:
            entries = sorted(sub.iterdir())
        except OSError:
            entries = []
        direct_files = [p for p in entries if p.is_file()]
        child_dirs = [
            p
            for p in entries
            if p.is_dir() and not p.name.startswith(".") and p.name.lower() not in _SKIP_PARENT_SCAN_DIRS
        ]
        child_names_low = {p.name.lower() for p in child_dirs}
        has_engine_layout = (
            "engine" in child_names_low
            or "binaries" in child_names_low
            or any(n.endswith("_data") for n in child_names_low)
        )
        if not has_engine_layout and child_dirs:
            non_engine_children = [
                c
                for c in child_dirs
                if c.name.lower() not in _ENGINE_SUBDIR_NAMES
                and c.name.lower() not in IGNORED_DIRS
            ]
            # Check how many child dirs look like distinct games
            game_children = [
                c
                for c in non_engine_children
                if _looks_like_single_game_dir(c) or _dir_has_any_game_exe(c)
            ]
            # Case A: Category / random grouping folder with 2+ separate games inside (e.g. D:\Games\New folder\GameA + GameB)
            if len(game_children) >= 2:
                for gc in game_children:
                    _scan_subfolder_entry(gc, result, label=label, pe_reader=pe_reader, depth=depth + 1)
                return
            # Case B: Single-game zip/random wrapper folder (e.g. D:\Games\xyz123\Hollow Knight\Hollow Knight.exe)
            # Only unwrap when the outer folder is random/generic (never replace a real game folder with an inner build dir).
            if (
                len(game_children) == 1
                and len(non_engine_children) == 1
                and not direct_files
                and looks_like_random_or_generic_folder(sub.name)
            ):
                inner = game_children[0]
                hint = inner.name if not looks_like_random_or_generic_folder(inner.name) else sub.name
                _register_game_candidate(result, inner, title_folder_hint=hint, label=label, pe_reader=pe_reader)
                return

    _register_game_candidate(result, sub, title_folder_hint=sub.name, label=label, pe_reader=pe_reader)


def scan_folder(
    folder: str | Path, *, label: str = "Folder", pe_reader=read_pe_version_strings
) -> ScanResult:
    """Scan either a parent games directory (one game per subfolder, incl. category subfolders) or a single game folder."""
    root = Path(folder)
    result = ScanResult()
    try:
        if not root.is_dir():
            return result
        children = sorted(root.iterdir())
    except OSError:
        return result

    # If the user picked an individual game folder directly (e.g. D:\Games\Elden Ring), register it as 1 game!
    if _looks_like_single_game_dir(root):
        _register_game_candidate(result, root, title_folder_hint=root.name, label=label, pe_reader=pe_reader)
        return result

    for sub in children:
        try:
            if not sub.is_dir():
                result.skipped.append(SkippedEntry(sub.name, sub, "not a directory"))
                continue
        except OSError:
            continue
        if sub.name.lower() in _SKIP_PARENT_SCAN_DIRS or sub.name.startswith("."):
            continue
        _scan_subfolder_entry(sub, result, label=label, pe_reader=pe_reader, depth=0)
    return result


# -- Live suggestion of unregistered running games ----------------------------


def suggest_running_games(
    conn: sqlite3.Connection,
    processes: Sequence[ProcessInfo],
    *,
    search_roots: Iterable[Path] = (),
    pe_reader=read_pe_version_strings,
) -> list[RunningSuggestion]:
    """Identify currently running, unregistered processes inside known game folders.

    Read-only: returns suggestions instead of mutating the database.
    """
    matcher = load_matcher(conn)
    norm_roots = [(r, normalize_path(str(r))) for r in search_roots]
    suggestions: list[RunningSuggestion] = []
    seen_keys: set[tuple[str, str]] = set()

    for proc in processes:
        if not proc.exe_path:
            continue
        if matcher.match(proc):
            continue  # already tracked
        exe = Path(proc.exe_path)
        if is_ignored_exe(exe):
            continue
        norm_exe = normalize_path(proc.exe_path)

        matched_folder: Path | None = None
        top_name: str | None = None
        for root_path, norm_root in norm_roots:
            prefix = norm_root + "/"
            if norm_exe.startswith(prefix):
                # Preserve original casing of the top subfolder from proc.exe_path.
                root_part_count = len(norm_root.split("/"))
                orig_parts = re.split(r"[\\/]+", proc.exe_path.strip().rstrip("\\/"))
                if len(orig_parts) > root_part_count:
                    top_name = orig_parts[root_part_count]
                    matched_folder = root_path / top_name
                break

        if matched_folder is None and proc.name.lower() not in KNOWN_CATALOG:
            continue

        title, src = resolve_title(exe, top_folder_name=top_name, pe_reader=pe_reader)
        if is_non_game_app(title, exe_name=proc.name):
            continue
        # Deduplicate multi-process games (e.g. two PBZ.exe binaries in one install dir).
        dedup_key = (
            title.casefold(),
            normalize_path(str(matched_folder)) if matched_folder else norm_exe,
        )
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        suggestions.append(
            RunningSuggestion(
                pid=proc.pid,
                process_name=proc.name,
                exe_path=proc.exe_path,
                suggested_title=title,
                title_source=src,
                install_dir=str(matched_folder) if matched_folder else None,
            )
        )
    return suggestions


# -- Registration helper ------------------------------------------------------


def register_discovered(
    conn: sqlite3.Connection,
    games: Sequence[DiscoveredGame],
    *,
    by_folder: bool = False,
    clock: Clock = utc_now,
) -> RegistrationSummary:
    """Register discovered games idempotently; unifies matches by title, Steam AppID, or install folder."""
    added: list[tuple[int, str]] = []
    already: list[str] = []
    skipped: list[tuple[str, str]] = []

    def _find_by_install_dir(idir: Path) -> int | None:
        want = normalize_path(str(idir))
        if not want:
            return None
        want_nodrive = want[2:] if len(want) >= 3 and want[1] == ":" else want
        for r in conn.execute(
            "SELECT game_id, install_dir FROM game_executables WHERE excluded = 0 AND install_dir IS NOT NULL"
        ):
            stored = normalize_path(str(r["install_dir"]))
            if stored == want:
                return int(r["game_id"])
            if stored.startswith("{drive}:") and stored[len("{drive}:"):] == want_nodrive:
                return int(r["game_id"])
        return None

    def _attach_execs(target_gid: int, g: DiscoveredGame) -> None:
        all_exes = [p for p in ([g.primary_exe] + list(g.candidate_exes)) if p is not None]
        ac_exes = [p for p in all_exes if is_anticheat_process(p.name)]
        if ac_exes:
            preferred = [p for p in ac_exes if "shipping" in p.name.lower()] or ac_exes
            added_names: set[str] = set()
            for exe in preferred:
                key = exe.name.lower()
                if key not in added_names:
                    add_executable(conn, target_gid, process_name=exe.name, clock=clock)
                    added_names.add(key)
        elif by_folder or g.primary_exe is None:
            add_executable(conn, target_gid, install_dir=str(g.install_dir), clock=clock)
            for helper in DEFAULT_FOLDER_EXCLUDED_PROCESSES:
                add_executable(conn, target_gid, process_name=helper, excluded=True, clock=clock)
        else:
            exes_to_add = [g.primary_exe]
            for cand in g.candidate_exes:
                if cand not in exes_to_add and "shipping" in cand.name.lower():
                    exes_to_add.append(cand)
            for exe in exes_to_add:
                add_executable(conn, target_gid, exe_path=str(exe), clock=clock)

    with transaction(conn):
        for g in games:
            existing = find_game_loose(conn, g.title)
            matched_alt = False
            if existing is None and g.steam_appid:
                existing = find_game_by_external_id(conn, "steam", g.steam_appid)
                matched_alt = existing is not None
            if existing is None and g.install_dir:
                dir_gid = _find_by_install_dir(g.install_dir)
                if dir_gid is not None:
                    row = conn.execute("SELECT id, name FROM games WHERE id = ?", (dir_gid,)).fetchone()
                    if row is not None:
                        from .registry import Game

                        existing = Game(int(row["id"]), str(row["name"]))
                        matched_alt = True
            if existing is not None:
                if g.steam_appid:
                    owner = find_game_by_external_id(conn, "steam", g.steam_appid)
                    if owner is None or owner.id == existing.id:
                        set_external_id(conn, existing.id, "steam", g.steam_appid, clock=clock)
                if g.xbox_title_id:
                    set_external_id(conn, existing.id, "xbox", g.xbox_title_id, clock=clock)
                if matched_alt and g.title.casefold() != existing.name.casefold():
                    try:
                        add_alias(conn, existing.id, g.title)
                    except RegistryError:
                        pass
                    has_exec = conn.execute(
                        "SELECT 1 FROM game_executables WHERE game_id = ? AND excluded = 0 LIMIT 1",
                        (existing.id,),
                    ).fetchone()
                    if has_exec is None and (by_folder or g.primary_exe is not None or g.install_dir.is_dir()):
                        _attach_execs(existing.id, g)
                already.append(g.title)
                continue
            if not by_folder and g.primary_exe is None and not g.install_dir.is_dir():
                skipped.append((g.title, "no executable or install directory"))
                continue
            game_id = add_game(conn, g.title, clock=clock)
            if g.steam_appid:
                set_external_id(conn, game_id, "steam", g.steam_appid, clock=clock)
            if g.xbox_title_id:
                set_external_id(conn, game_id, "xbox", g.xbox_title_id, clock=clock)
            _attach_execs(game_id, g)
            added.append((game_id, g.title))

    return RegistrationSummary(added=added, already_registered=already, skipped=skipped)
