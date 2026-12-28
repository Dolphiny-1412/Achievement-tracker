"""Phase 1 tests for Decision B (Option B1) + Decision G (Option 1A) path helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from achievement_tracker import paths


def test_migration_backups_dir_dev_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dev_root = tmp_path / "dev checkout with spaces"
    dev_root.mkdir()
    (dev_root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    monkeypatch.delenv(paths.ENV_DB, raising=False)

    assert paths.is_dev_checkout(dev_root) is True
    assert paths.migration_backups_dir(app_dir=dev_root) == dev_root / "backups"


def test_migration_backups_dir_portable_inside_data(tmp_path: Path) -> None:
    portable_root = tmp_path / "USB Portable"
    portable_root.mkdir()
    (portable_root / paths.PORTABLE_FLAG_NAME).write_text("portable", encoding="utf-8")
    # Even if pyproject.toml also existed, portable.flag MUST take precedence
    (portable_root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")

    assert paths.is_portable(portable_root) is True
    assert paths.is_dev_checkout(portable_root) is False
    assert paths.migration_backups_dir(app_dir=portable_root) == portable_root / "data" / "backups"


def test_migration_backups_dir_installed_never_targets_install_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_dir = tmp_path / "Program Files" / "AchievementTracker"
    install_dir.mkdir(parents=True)
    fake_local = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(paths.sys, "platform", "win32")

    assert paths.is_portable(install_dir) is False
    assert paths.is_dev_checkout(install_dir) is False
    resolved = paths.migration_backups_dir(app_dir=install_dir)
    assert resolved == fake_local / "AchievementTracker" / "backups"
    assert install_dir not in resolved.parents and resolved != install_dir


def test_migration_backups_dir_decision_g_option_1a_ignores_custom_db_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision G Option 1A: $ACHIEVEMENT_TRACKER_DB does NOT alter migration_backups_dir()."""
    custom_db = tmp_path / "external_dir" / "custom.db"
    monkeypatch.setenv(paths.ENV_DB, str(custom_db))

    # Dev checkout -> still <project_root>/backups/
    dev_root = tmp_path / "repo"
    dev_root.mkdir()
    (dev_root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    assert paths.default_db_path(app_dir=dev_root) == custom_db
    assert paths.migration_backups_dir(app_dir=dev_root) == dev_root / "backups"

    # Portable -> still <portable_root>/data/backups/
    port_root = tmp_path / "usb"
    port_root.mkdir()
    (port_root / paths.PORTABLE_FLAG_NAME).write_text("1", encoding="utf-8")
    assert paths.migration_backups_dir(app_dir=port_root) == port_root / "data" / "backups"

    # Explicit override_dir takes precedence when intentionally passed
    explicit = tmp_path / "custom_backups"
    assert paths.migration_backups_dir(app_dir=dev_root, override_dir=explicit) == explicit


def test_local_device_id_path_is_always_host_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_local = tmp_path / "HostLocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(paths.sys, "platform", "win32")

    # Even if APP_DIR points to a portable USB folder, local_device_id.json stays on host PC
    usb_dir = tmp_path / "USB"
    usb_dir.mkdir()
    (usb_dir / paths.PORTABLE_FLAG_NAME).write_text("1", encoding="utf-8")
    monkeypatch.setenv(paths.ENV_APP_DIR, str(usb_dir))

    dev_id_path = paths.local_device_id_path()
    assert dev_id_path == fake_local / "AchievementTracker" / "local_device_id.json"
    assert usb_dir not in dev_id_path.parents
