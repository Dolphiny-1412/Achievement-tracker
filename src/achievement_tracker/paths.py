"""Where the database lives.

For now there is one rule: ``$ACHIEVEMENT_TRACKER_DB`` if set, otherwise the
per-user application data directory. Portable mode (a ``portable.flag``
marker next to the app) is milestone 3 and will only change the base
directory chosen here.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_DB = "ACHIEVEMENT_TRACKER_DB"
APP_DIR_NAME = "AchievementTracker"


def default_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "achievement-tracker"


def default_db_path() -> Path:
    override = os.environ.get(ENV_DB)
    if override:
        return Path(override)
    return default_data_dir() / "tracker.db"
