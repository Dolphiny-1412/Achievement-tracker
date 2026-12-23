"""Tests for native Windows .exe launcher, uninstaller, and single-file Setup Wizard installer."""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from achievement_tracker.installer import (
    build_windows_installer,
    compile_launcher_exe,
    compile_uninstaller_exe,
    find_csc_exe,
)


def _make_fake_embed_python_zip(zip_path: Path) -> Path:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("python.exe", b"MZ" + b"\x00" * 64)
        zf.writestr("pythonw.exe", b"MZ" + b"\x00" * 64)
        zf.writestr("python313._pth", "python313.zip\n.\n#import site\n")
    return zip_path


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only .NET csc.exe build")
def test_compile_launcher_and_uninstaller_exes(tmp_path: Path) -> None:
    csc = find_csc_exe()
    assert csc.is_file()
    launcher = compile_launcher_exe(tmp_path / "AchievementTracker.exe")
    assert launcher.is_file() and launcher.stat().st_size > 4096
    uninstaller = compile_uninstaller_exe(tmp_path / "Uninstall.exe")
    assert uninstaller.is_file() and uninstaller.stat().st_size > 4096


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only Setup.exe test")
def test_build_and_silent_install_upgrade_roundtrip(tmp_path: Path) -> None:
    fake_embed = _make_fake_embed_python_zip(tmp_path / "python-embed.zip")
    setup_exe = tmp_path / "AchievementTracker-Setup.exe"
    summary = build_windows_installer(setup_exe, python_embed_zip=fake_embed, overwrite=True)
    assert summary.installer_exe == setup_exe
    assert setup_exe.is_file() and summary.size_bytes > 50_000
    assert len(summary.sha256) == 64

    install_dir = tmp_path / "InstalledApp"
    # 1. Fresh silent install (no desktop/start-menu shortcuts, no registry writes, no launch)
    proc = subprocess.run(
        [
            str(setup_exe),
            "--silent",
            "--dir",
            str(install_dir),
            "--no-shortcuts",
            "--no-startup",
            "--no-launch",
            "--no-register",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert (install_dir / "AchievementTracker.exe").is_file()
    assert (install_dir / "Uninstall.exe").is_file()
    assert (install_dir / "trophy.ico").is_file()
    assert (install_dir / "runtime" / "python.exe").is_file()
    assert (install_dir / "app" / "achievement_tracker" / "__init__.py").is_file()
    # Installed mode must NOT drop portable.flag so user data stays safe in %LOCALAPPDATA%
    assert not (install_dir / "portable.flag").exists()

    # 2. In-place upgrade removes stale app/ files cleanly
    stale = install_dir / "app" / "stale_old_file.py"
    stale.write_text("# old", encoding="utf-8")
    proc2 = subprocess.run(
        [
            str(setup_exe),
            "--silent",
            "--dir",
            str(install_dir),
            "--no-shortcuts",
            "--no-startup",
            "--no-launch",
            "--no-register",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert not stale.exists()
    assert (install_dir / "AchievementTracker.exe").is_file()
