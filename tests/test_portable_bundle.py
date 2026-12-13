from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from achievement_tracker.cli import main as cli_main
from achievement_tracker.portable import PortableBuildError, build_portable_bundle
from achievement_tracker.registry import add_game


def test_build_portable_bundle_and_run_isolated_subprocess(tmp_path: Path) -> None:
    bundle = tmp_path / "AchievementTracker-Portable"
    summary = build_portable_bundle(bundle)
    assert summary.output_dir == bundle.resolve()
    assert summary.embedded_python is False
    assert summary.database_copied is False
    assert (bundle / "portable.flag").is_file()
    assert (bundle / "Launch Achievement Tracker.bat").is_file()
    assert (bundle / "achievement-tracker.bat").is_file()
    assert (bundle / "PORTABLE-README.txt").is_file()
    assert (bundle / "app" / "achievement_tracker" / "__main__.py").is_file()
    assert not list((bundle / "app").rglob("__pycache__"))

    # Refuses non-empty dir unless overwrite=True
    with pytest.raises(PortableBuildError, match="not empty"):
        build_portable_bundle(bundle)

    # Running python -m achievement_tracker status from the bundle auto-detects
    # portable.flag WITHOUT setting ACHIEVEMENT_TRACKER_APP_DIR.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("ACHIEVEMENT_TRACKER_APP_DIR", "ACHIEVEMENT_TRACKER_DB")
    }
    env["PYTHONPATH"] = str(bundle / "app")
    proc = subprocess.run(
        [sys.executable, "-m", "achievement_tracker", "status"],
        cwd=str(bundle),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "portable" in proc.stdout.splitlines()[0]
    assert str((bundle / "data").resolve()) in proc.stdout


def test_build_portable_copies_db_and_safe_icons_never_secrets(
    conn: sqlite3.Connection, db_path: Path, tmp_path: Path, clock
) -> None:
    add_game(conn, "Lethal Company", clock=clock)
    # Create one valid cached icon, one stray non-icon file, and a fake .env secret
    icons_dir = db_path.parent / "cache" / "icons" / "steam"
    icons_dir.mkdir(parents=True)
    valid_name = "a" * 24 + ".png"
    (icons_dir / valid_name).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    (icons_dir / "not-an-icon.txt").write_text("ignore me", encoding="utf-8")
    (db_path.parent / ".env").write_text("STEAM_API_KEY=secret", encoding="utf-8")

    bundle = tmp_path / "USB"
    summary = build_portable_bundle(
        bundle,
        include_db_path=db_path,
        include_icons=True,
    )
    assert summary.database_copied is True
    assert summary.icons_copied == 1
    assert (bundle / "data" / "cache" / "icons" / "steam" / valid_name).is_file()
    assert not (bundle / "data" / "cache" / "icons" / "steam" / "not-an-icon.txt").exists()
    assert not (bundle / "data" / ".env").exists()

    # Copied DB is intact and has our game
    check_conn = sqlite3.connect(str(bundle / "data" / "tracker.db"))
    try:
        assert check_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        names = [r[0] for r in check_conn.execute("SELECT name FROM games").fetchall()]
        assert names == ["Lethal Company"]
    finally:
        check_conn.close()


def test_build_portable_embed_python_pth_and_zip_slip_rejection(tmp_path: Path) -> None:
    good_zip = tmp_path / "python-embed.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("python.exe", b"MZ")
        zf.writestr("python313._pth", "python313.zip\r\n.\r\n")

    bundle = tmp_path / "WithEmbed"
    summary = build_portable_bundle(bundle, python_embed_zip=good_zip)
    assert summary.embedded_python is True
    pth_text = (bundle / "runtime" / "python313._pth").read_text(encoding="utf-8")
    assert r"..\app" in pth_text

    # Malicious Zip Slip archive must be rejected
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../escaped.txt", b"pwned")
    with pytest.raises(PortableBuildError, match="unsafe zip entry"):
        build_portable_bundle(tmp_path / "EvilOut", python_embed_zip=evil_zip)


def test_cli_build_portable_end_to_end(db_path: Path, conn, tmp_path: Path, capsys) -> None:
    add_game(conn, "Zenless Zone Zero")
    out = tmp_path / "CLI-Bundle"
    rc = cli_main(["--db", str(db_path), "build-portable", str(out), "--include-data"])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "built portable bundle:" in stdout
    assert "online backup API" in stdout
    assert (out / "data" / "tracker.db").is_file()
