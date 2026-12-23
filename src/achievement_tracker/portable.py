"""Portable Windows USB bundle builder.

Why a dedicated packager:
* On 64-bit Windows, the tracker's entire runtime (SQLite, HTTP dashboard,
  TCP connector, zero-handle ``WindowsSnapshotProcessProvider``, PE title
  reader, Windows Credential Manager, and Layer 3 adapters) uses **only** the
  Python standard library — zero compiled wheels or ``pip install`` required.
* Copying ``achievement_tracker`` into ``<bundle>/app/``, placing
  ``portable.flag`` at ``<bundle>/portable.flag``, and optionally extracting
  the official Windows embeddable Python ZIP into ``<bundle>/runtime/`` yields
  a self-contained USB-portable folder that runs on any Windows 10/11 PC.
* When ``include_db_path`` is passed, the database is copied via SQLite's
  online backup API (:func:`backup_database`) — never a raw file copy — and OS
  credentials / ``.env`` files are NEVER copied into the portable folder.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .backup import BackupError, backup_database, restore_database
from .icons import is_safe_cached_relpath
from .paths import PORTABLE_FLAG_NAME

_LAUNCH_BAT = """@echo off
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\\" set "ROOT=%ROOT:~0,-1%"
set "ACHIEVEMENT_TRACKER_APP_DIR=%ROOT%"
set "PYTHONPATH=%ROOT%\\app"

if exist "%ROOT%\\runtime\\python.exe" (
    "%ROOT%\\runtime\\python.exe" -m achievement_tracker serve --with-monitor --with-connector %*
) else (
    where py >nul 2>nul
    if %errorlevel%==0 (
        py -3 -m achievement_tracker serve --with-monitor --with-connector %*
    ) else (
        python -m achievement_tracker serve --with-monitor --with-connector %*
    )
)
if errorlevel 1 (
    echo.
    echo Achievement Tracker exited with an error. Press any key to close.
    pause >nul
)
"""

_CLI_BAT = """@echo off
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\\" set "ROOT=%ROOT:~0,-1%"
set "ACHIEVEMENT_TRACKER_APP_DIR=%ROOT%"
set "PYTHONPATH=%ROOT%\\app"

if exist "%ROOT%\\runtime\\python.exe" (
    "%ROOT%\\runtime\\python.exe" -m achievement_tracker %*
) else (
    where py >nul 2>nul
    if %errorlevel%==0 (
        py -3 -m achievement_tracker %*
    ) else (
        python -m achievement_tracker %*
    )
)
"""

_TRAY_VBS = """' Silent Windows System Tray launcher (no console window)
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = root
embedPy = root & "\\runtime\\pythonw.exe"
If fso.FileExists(embedPy) Then
    cmd = Chr(34) & embedPy & Chr(34) & " -m achievement_tracker tray --with-connector"
Else
    cmd = "pythonw -m achievement_tracker tray --with-connector"
End If
sh.Run cmd, 0, False
"""

_UPDATE_BAT = """@echo off
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\\" set "ROOT=%ROOT:~0,-1%"
set "ACHIEVEMENT_TRACKER_APP_DIR=%ROOT%"
set "PYTHONPATH=%ROOT%\\app"

echo ============================================================
echo   Achievement Tracker - Import Data From Older Version
echo ============================================================
echo.
echo Pick your PREVIOUS Achievement Tracker folder in the window
echo that opens (or drag-and-drop your old folder onto this file).
echo Your games, achievements, playtime, icons, and settings will
echo be safely copied and upgraded into this new version.
echo.

if exist "%ROOT%\\runtime\\python.exe" (
    "%ROOT%\\runtime\\python.exe" -m achievement_tracker import-portable-data %*
) else (
    where py >nul 2>nul
    if %errorlevel%==0 (
        py -3 -m achievement_tracker import-portable-data %*
    ) else (
        python -m achievement_tracker import-portable-data %*
    )
)
echo.
pause
"""

_PORTABLE_README = """Universal Portable Achievement Tracker (Portable Bundle)
========================================================

How to run:
  - Double-click "Launch in System Tray.vbs" to run silently in the Windows
    system tray (no black console window) and open http://127.0.0.1:8765/.
  - Or double-click "Launch Achievement Tracker.bat" to run with a visible log
    console window.
  - Use "achievement-tracker.bat <command>" from cmd for CLI commands
    (e.g. "achievement-tracker.bat status", "achievement-tracker.bat score",
    "achievement-tracker.bat scan --steam --add --by-folder").

Portable mode:
  - Because "portable.flag" sits next to these launchers, ALL tracker data
    (tracker.db, backups, and cached icons) stays inside the "data\\" folder.
  - Copy this entire folder onto a USB drive to take your history to another PC.
  - If a removable drive letter changes on another PC (e.g. D: -> E:), run:
      achievement-tracker.bat relocate-drive D E

Security note:
  - Optional API keys and tokens saved in Windows Credential Manager are NEVER
    copied into this portable folder. Already-synced achievements and cached
    icons work 100% offline with zero keys on any PC.
"""


class PortableBuildError(RuntimeError):
    """Building a portable bundle failed."""


@dataclass(frozen=True)
class PortableBuildSummary:
    output_dir: Path
    embedded_python: bool
    database_copied: bool
    icons_copied: int
    zip_path: Path | None = None
    zip_sha256: str | None = None


def _package_source_dir() -> Path:
    return Path(__file__).resolve().parent


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_embed_python(
    zip_path: Path, runtime_dir: Path, *, expected_sha256: str | None = None
) -> None:
    if not zip_path.is_file():
        raise PortableBuildError(f"embeddable Python zip not found: {zip_path}")
    if expected_sha256 is not None:
        actual = _sha256_file(zip_path).lower()
        want = expected_sha256.strip().lower()
        if actual != want:
            raise PortableBuildError(
                f"embeddable Python SHA-256 mismatch: expected {want}, got {actual}"
            )
    runtime_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = runtime_dir.resolve()
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                target = (resolved_root / member.filename).resolve()
                if target != resolved_root and resolved_root not in target.parents:
                    raise PortableBuildError(
                        f"refusing unsafe zip entry escaping runtime dir: {member.filename!r}"
                    )
            zf.extractall(resolved_root)
    except zipfile.BadZipFile as exc:
        raise PortableBuildError(f"invalid zip file {zip_path}: {exc}") from exc

    if not (runtime_dir / "python.exe").is_file():
        raise PortableBuildError(
            f"{zip_path.name} does not contain python.exe at its root (expected official Windows embeddable zip)"
        )

    # Configure python3xx._pth so embedded Python sees ..\app without needing PYTHONPATH
    pth_files = sorted(runtime_dir.glob("python*._pth"))
    for pth in pth_files:
        lines = pth.read_text(encoding="utf-8", errors="replace").splitlines()
        cleaned = [ln for ln in lines if ln.strip() != r"..\app"]
        cleaned.append(r"..\app")
        pth.write_text("\r\n".join(cleaned) + "\r\n", encoding="utf-8")


def _copy_icons(src_icons_dir: Path, dst_icons_dir: Path) -> int:
    if not src_icons_dir.is_dir():
        return 0
    copied = 0
    for plat_dir in sorted(src_icons_dir.iterdir()):
        if not plat_dir.is_dir():
            continue
        for f in sorted(plat_dir.iterdir()):
            if not f.is_file():
                continue
            rel = f"{plat_dir.name}/{f.name}"
            if not is_safe_cached_relpath(rel):
                continue
            out = dst_icons_dir / plat_dir.name / f.name
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, out)
            copied += 1
    return copied


def _zip_bundle(bundle_dir: Path) -> tuple[Path, str]:
    zip_path = bundle_dir.with_suffix(".zip")
    root_name = bundle_dir.name
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(bundle_dir.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(bundle_dir).as_posix()
                zf.write(file_path, f"{root_name}/{rel}")
    digest = _sha256_file(zip_path)
    sha_file = zip_path.with_name(f"{zip_path.name}.sha256")
    sha_file.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    return zip_path, digest


def build_portable_bundle(
    output_dir: str | Path,
    *,
    python_embed_zip: Path | None = None,
    python_embed_sha256: str | None = None,
    include_db_path: Path | None = None,
    include_icons: bool = False,
    make_zip: bool = False,
    overwrite: bool = False,
) -> PortableBuildSummary:
    """Create a self-contained portable Windows bundle in ``output_dir``."""
    out = Path(output_dir).resolve()
    pkg_src = _package_source_dir()
    if out == pkg_src or pkg_src in out.parents or out in pkg_src.parents:
        raise PortableBuildError("output directory must be outside the package source tree")
    if out.exists():
        if not out.is_dir():
            raise PortableBuildError(f"output path exists and is not a directory: {out}")
        if any(out.iterdir()) and not overwrite:
            raise PortableBuildError(
                f"output directory is not empty: {out} (pass --overwrite to replace)"
            )
    out.mkdir(parents=True, exist_ok=True)

    # 1. Copy pure-Python package into <out>/app/achievement_tracker/
    dst_pkg = out / "app" / "achievement_tracker"
    if dst_pkg.exists():
        shutil.rmtree(dst_pkg)
    shutil.copytree(
        pkg_src,
        dst_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    # 2. Write portable.flag + Windows launchers + README
    (out / PORTABLE_FLAG_NAME).write_text(
        "Presence of this file enables portable mode (data stored in ./data/).\r\n",
        encoding="utf-8",
    )
    (out / "Launch Achievement Tracker.bat").write_text(_LAUNCH_BAT, encoding="utf-8", newline="\r\n")
    (out / "Launch in System Tray.vbs").write_text(_TRAY_VBS, encoding="utf-8", newline="\r\n")
    (out / "Update From Older Version.bat").write_text(_UPDATE_BAT, encoding="utf-8", newline="\r\n")
    (out / "achievement-tracker.bat").write_text(_CLI_BAT, encoding="utf-8", newline="\r\n")
    (out / "PORTABLE-README.txt").write_text(_PORTABLE_README, encoding="utf-8", newline="\r\n")
    if sys.platform == "win32" and "PYTEST_CURRENT_TEST" not in os.environ:
        try:
            from .installer import InstallerBuildError, compile_launcher_exe
            from .tray import build_tray_ico_bytes

            ico_path = out / "trophy.ico"
            ico_path.write_bytes(build_tray_ico_bytes())
            compile_launcher_exe(out / "AchievementTracker.exe", icon_path=ico_path)
        except (InstallerBuildError, OSError):
            pass

    # 3. Optional embedded Windows Python runtime
    embedded = False
    if python_embed_zip is not None:
        runtime_dir = out / "runtime"
        if runtime_dir.exists():
            shutil.rmtree(runtime_dir)
        _extract_embed_python(
            Path(python_embed_zip), runtime_dir, expected_sha256=python_embed_sha256
        )
        embedded = True

    # 4. Optional live online SQLite backup + cached icons (never secrets!)
    data_dir = out / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_copied = False
    icons_copied = 0
    if include_db_path is not None:
        src_db = Path(include_db_path)
        if not src_db.is_file():
            raise PortableBuildError(f"source database not found: {src_db}")
        backup_database(src_db, data_dir / "tracker.db")
        db_copied = True
        if include_icons:
            icons_copied = _copy_icons(src_db.parent / "cache" / "icons", data_dir / "cache" / "icons")

    zip_path: Path | None = None
    zip_sha256: str | None = None
    if make_zip:
        zip_path, zip_sha256 = _zip_bundle(out)

    return PortableBuildSummary(
        output_dir=out,
        embedded_python=embedded,
        database_copied=db_copied,
        icons_copied=icons_copied,
        zip_path=zip_path,
        zip_sha256=zip_sha256,
    )


_SAFE_CONFIG_FILES: tuple[str, ...] = (
    "settings.json",
    "plugins.json",
    "watchers.json",
    "psn_lookup.json",
    "valorant_state.json",
    "hoyolab_zzz_state.json",
    "account_profiles.json",
)


@dataclass(frozen=True)
class PortableImportSummary:
    source_data_dir: Path
    target_data_dir: Path
    schema_version: int
    configs_copied: int
    icons_copied: int


def import_portable_data(
    source_folder: str | Path,
    target_data_dir: str | Path,
) -> PortableImportSummary:
    """Safely migrate an older Achievement Tracker folder's DB, configs, and icons into ``target_data_dir``.

    Accepts either an older portable root folder (containing ``data/tracker.db``)
    or a ``data`` directory directly (containing ``tracker.db``). Never copies
    secrets or credentials, verifies SQLite integrity, and auto-migrates older schemas.
    """
    raw_src = Path(source_folder).expanduser().resolve()
    if not raw_src.is_dir():
        raise PortableBuildError(f"selected folder does not exist: {raw_src}")

    if (raw_src / "tracker.db").is_file():
        src_data = raw_src
    elif (raw_src / "data" / "tracker.db").is_file():
        src_data = raw_src / "data"
    else:
        raise PortableBuildError(
            f"no tracker.db found in {raw_src} or {raw_src / 'data'} — pick your previous Achievement Tracker folder"
        )

    dst_data = Path(target_data_dir).resolve()
    if src_data == dst_data:
        raise PortableBuildError("source and destination data folders are the same folder")
    dst_data.mkdir(parents=True, exist_ok=True)

    try:
        res = restore_database(
            src_data / "tracker.db",
            dst_data / "tracker.db",
            safety_backup=(dst_data / "tracker.db").is_file(),
        )
    except BackupError as exc:
        raise PortableBuildError(f"database migration failed: {exc}") from exc

    configs_copied = 0
    for fn in _SAFE_CONFIG_FILES:
        src_cfg = src_data / fn
        if src_cfg.is_file():
            shutil.copy2(src_cfg, dst_data / fn)
            configs_copied += 1

    icons_copied = _copy_icons(src_data / "cache" / "icons", dst_data / "cache" / "icons")
    src_sounds = src_data / "sounds"
    if src_sounds.is_dir():
        dst_sounds = dst_data / "sounds"
        for fn in ("custom_unlock.wav", "custom_platinum.wav"):
            sf = src_sounds / fn
            if sf.is_file():
                dst_sounds.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sf, dst_sounds / fn)
                configs_copied += 1
    return PortableImportSummary(
        source_data_dir=src_data,
        target_data_dir=dst_data,
        schema_version=res.schema_version,
        configs_copied=configs_copied,
        icons_copied=icons_copied,
    )
