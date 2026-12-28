"""Where the database and backups live (installed vs portable mode).

Portable mode vs installed mode differ **only** in the base data directory:

* If a marker file named ``portable.flag`` exists next to the application
  (:func:`app_root`), the tracker runs in **portable mode** and stores its
  database and backups inside ``<app_root>/data/``.
* Otherwise it runs in **installed mode** and uses the OS per-user data
  directory (``%LOCALAPPDATA%\\AchievementTracker`` on Windows).
* Setting ``$ACHIEVEMENT_TRACKER_DB`` overrides the database path explicitly.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_DB = "ACHIEVEMENT_TRACKER_DB"
ENV_APP_DIR = "ACHIEVEMENT_TRACKER_APP_DIR"
APP_DIR_NAME = "AchievementTracker"
PORTABLE_FLAG_NAME = "portable.flag"


def app_root() -> Path:
    """Directory considered "next to the app" for ``portable.flag`` lookup."""
    override = os.environ.get(ENV_APP_DIR)
    if override:
        return Path(override).resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    # Editable / source checkout (<repo>/src/achievement_tracker/paths.py)
    # OR portable bundle (<bundle>/app/achievement_tracker/paths.py).
    bundle_candidate = Path(__file__).resolve().parents[2]
    if (bundle_candidate / PORTABLE_FLAG_NAME).is_file() or (
        bundle_candidate / "pyproject.toml"
    ).is_file():
        return bundle_candidate
    return Path(sys.executable).resolve().parent


def is_portable(app_dir: Path | None = None) -> bool:
    """Return True when ``portable.flag`` exists next to the app."""
    root = app_dir if app_dir is not None else app_root()
    return (root / PORTABLE_FLAG_NAME).is_file()


def installed_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "achievement-tracker"


def default_data_dir(*, app_dir: Path | None = None) -> Path:
    """Base data directory: ``<app_dir>/data`` in portable mode, else user dir."""
    root = app_dir if app_dir is not None else app_root()
    if is_portable(root):
        return root / "data"
    return installed_data_dir()


def default_db_path(*, app_dir: Path | None = None) -> Path:
    override = os.environ.get(ENV_DB)
    if override:
        return Path(override)
    return default_data_dir(app_dir=app_dir) / "tracker.db"


def default_backups_dir(*, app_dir: Path | None = None) -> Path:
    return default_data_dir(app_dir=app_dir) / "backups"


def default_icons_dir(*, app_dir: Path | None = None) -> Path:
    return default_data_dir(app_dir=app_dir) / "cache" / "icons"


def is_dev_checkout(app_dir: Path | None = None) -> bool:
    """Return True when running from a source/development checkout (not frozen or portable)."""
    if app_dir is None and getattr(sys, "frozen", False):
        return False
    root = app_dir if app_dir is not None else app_root()
    if is_portable(root):
        return False
    return (root / "pyproject.toml").is_file()


def migration_backups_dir(
    *,
    app_dir: Path | None = None,
    override_dir: str | Path | None = None,
) -> Path:
    """Resolve the pre-migration backup destination (Decision B Option B1 + Decision G Option 1A).

    Precedence (strictly deterministic; never targets the executable install dir
    and never altered by ``$ACHIEVEMENT_TRACKER_DB``):
    1. Explicit ``override_dir`` if provided.
    2. Portable mode (``portable.flag`` present): ``<portable_root>/data/backups/``.
    3. Development checkout (``pyproject.toml`` present, not frozen, not portable):
       ``<project_root>/backups/``.
    4. Installed mode: ``<installed_data_dir>/backups/``
       (``%LOCALAPPDATA%\\AchievementTracker\\backups\\`` on Windows).
    """
    if override_dir is not None:
        return Path(override_dir)
    root = app_dir if app_dir is not None else app_root()
    if is_portable(root):
        return root / "data" / "backups"
    if is_dev_checkout(root):
        return root / "backups"
    return installed_data_dir() / "backups"


def local_device_id_path() -> Path:
    """Host-local path for ``local_device_id.json`` (stays host-PC local even in Portable USB mode)."""
    return installed_data_dir() / "local_device_id.json"
