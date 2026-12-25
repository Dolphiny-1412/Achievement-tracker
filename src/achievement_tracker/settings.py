"""Per-user dashboard settings stored locally in ``<data_dir>/settings.json``.

Portable (travels inside ``data/`` in portable USB mode), survives browser cache
clears, and never stores secrets or credentials.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

SETTINGS_FILENAME = "settings.json"

VALID_THEMES = frozenset(
    {
        "dark-modern",
        "modern-minimalist",
        "collectors-edition",
        "retro-archive",
        "cozy-workspace",
        "subtle-futurism",
    }
)
VALID_DATE_FORMATS = frozenset({"dd/mm/yyyy", "mm/dd/yyyy", "yyyy-mm-dd"})
VALID_ACH_SORTS = frozenset({"default", "recent", "rarity", "common", "grade", "title", "locked"})
VALID_NOTIFICATION_MODES = frozenset({"desktop", "web", "off"})
VALID_NOTIFICATION_POSITIONS = frozenset({"bottom-right", "bottom-left", "top-right", "top-left"})
VALID_SOUND_PACKS = frozenset({"classic", "playstation", "xbox", "retro", "soft"})
VALID_LAUNCH_MODES = frozenset({"app", "browser"})
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_DISCORD_APP_ID_RE = re.compile(r"^\d{17,20}$")


@dataclass(frozen=True)
class UserSettings:
    profile_name: str = ""
    theme: str = "dark-modern"
    accent_color: str = ""
    keep_revealed_spoilers: bool = True
    show_progress_bars: bool = True
    sound_enabled: bool = True
    sound_pack: str = "classic"
    sound_volume: int = 75
    date_format: str = "dd/mm/yyyy"
    combine_platform_playtime: bool = True
    default_ach_sort: str = "default"
    notification_mode: str = "desktop"
    notification_position: str = "bottom-right"
    launch_mode: str = "app"
    discord_rpc_enabled: bool = False
    discord_app_id: str = ""
    screen_watcher_enabled: bool = False
    ra_username: str = ""
    game_folders: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["game_folders"] = list(self.game_folders)
        return d


def load_user_settings(data_dir: Path) -> UserSettings:
    """Load validated per-user settings from ``<data_dir>/settings.json`` (defaults if absent)."""
    path = Path(data_dir) / SETTINGS_FILENAME
    if not path.is_file():
        return UserSettings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return UserSettings()
    if not isinstance(raw, dict):
        return UserSettings()
    return _coerce_settings(raw, base=UserSettings())


def _coerce_settings(updates: Mapping[str, Any], *, base: UserSettings) -> UserSettings:
    profile_name = base.profile_name
    if "profile_name" in updates:
        v = updates["profile_name"]
        if v is None:
            profile_name = ""
        elif isinstance(v, str):
            profile_name = v.strip()[:40]
        else:
            raise ValueError("profile_name must be a string")

    theme = base.theme
    if "theme" in updates:
        v = str(updates["theme"] or "").strip()
        if v not in VALID_THEMES:
            raise ValueError(f"theme must be one of {sorted(VALID_THEMES)}")
        theme = v

    def _bool_field(name: str, default: bool) -> bool:
        if name not in updates:
            return default
        v = updates[name]
        if not isinstance(v, bool):
            raise ValueError(f"{name} must be a boolean")
        return v

    date_format = base.date_format
    if "date_format" in updates:
        v = str(updates["date_format"] or "").strip().lower()
        if v not in VALID_DATE_FORMATS:
            raise ValueError(f"date_format must be one of {sorted(VALID_DATE_FORMATS)}")
        date_format = v

    default_ach_sort = base.default_ach_sort
    if "default_ach_sort" in updates:
        v = str(updates["default_ach_sort"] or "").strip().lower()
        if v not in VALID_ACH_SORTS:
            raise ValueError(f"default_ach_sort must be one of {sorted(VALID_ACH_SORTS)}")
        default_ach_sort = v

    notification_mode = base.notification_mode
    if "notification_mode" in updates:
        v = str(updates["notification_mode"] or "").strip().lower()
        if v not in VALID_NOTIFICATION_MODES:
            raise ValueError(f"notification_mode must be one of {sorted(VALID_NOTIFICATION_MODES)}")
        notification_mode = v

    notification_position = base.notification_position
    if "notification_position" in updates:
        v = str(updates["notification_position"] or "").strip().lower()
        if v not in VALID_NOTIFICATION_POSITIONS:
            raise ValueError(f"notification_position must be one of {sorted(VALID_NOTIFICATION_POSITIONS)}")
        notification_position = v

    sound_pack = base.sound_pack
    if "sound_pack" in updates:
        v = str(updates["sound_pack"] or "").strip().lower()
        if v not in VALID_SOUND_PACKS:
            raise ValueError(f"sound_pack must be one of {sorted(VALID_SOUND_PACKS)}")
        sound_pack = v

    sound_volume = base.sound_volume
    if "sound_volume" in updates:
        raw_vol = updates["sound_volume"]
        if isinstance(raw_vol, bool) or not isinstance(raw_vol, (int, float)):
            raise ValueError("sound_volume must be a number between 0 and 100")
        iv = int(round(float(raw_vol)))
        if iv < 0 or iv > 100:
            raise ValueError("sound_volume must be between 0 and 100")
        sound_volume = iv

    accent_color = base.accent_color
    if "accent_color" in updates:
        raw_ac = updates["accent_color"]
        if raw_ac is None or (isinstance(raw_ac, str) and not raw_ac.strip()):
            accent_color = ""
        elif isinstance(raw_ac, str) and _HEX_COLOR_RE.match(raw_ac.strip()):
            accent_color = raw_ac.strip().lower()
        else:
            raise ValueError("accent_color must be empty or a 6-digit hex color like #4fa3ff")

    discord_app_id = base.discord_app_id
    if "discord_app_id" in updates:
        raw_did = updates["discord_app_id"]
        if raw_did is None or (isinstance(raw_did, str) and not raw_did.strip()):
            discord_app_id = ""
        elif isinstance(raw_did, str) and _DISCORD_APP_ID_RE.match(raw_did.strip()):
            discord_app_id = raw_did.strip()
        else:
            raise ValueError("discord_app_id must be empty or a 17–20 digit Discord Application ID")

    launch_mode = base.launch_mode
    if "launch_mode" in updates:
        v = str(updates["launch_mode"] or "").strip().lower()
        if v not in VALID_LAUNCH_MODES:
            raise ValueError(f"launch_mode must be one of {sorted(VALID_LAUNCH_MODES)}")
        launch_mode = v

    ra_username = base.ra_username
    if "ra_username" in updates:
        raw_ra = updates["ra_username"]
        if raw_ra is None:
            ra_username = ""
        elif isinstance(raw_ra, str):
            ra_username = raw_ra.strip()[:40]
        else:
            raise ValueError("ra_username must be a string")

    game_folders = base.game_folders
    if "game_folders" in updates:
        raw_gf = updates["game_folders"]
        if not isinstance(raw_gf, (list, tuple)):
            raise ValueError("game_folders must be a list of folder paths")
        cleaned_gf: list[str] = []
        seen_gf: set[str] = set()
        for entry in raw_gf:
            s_entry = str(entry or "").strip()
            if not s_entry:
                continue
            k_entry = s_entry.casefold()
            if k_entry not in seen_gf:
                seen_gf.add(k_entry)
                cleaned_gf.append(s_entry)
        game_folders = tuple(cleaned_gf[:30])

    return UserSettings(
        profile_name=profile_name,
        theme=theme,
        accent_color=accent_color,
        keep_revealed_spoilers=_bool_field("keep_revealed_spoilers", base.keep_revealed_spoilers),
        show_progress_bars=_bool_field("show_progress_bars", base.show_progress_bars),
        sound_enabled=_bool_field("sound_enabled", base.sound_enabled),
        sound_pack=sound_pack,
        sound_volume=sound_volume,
        date_format=date_format,
        combine_platform_playtime=_bool_field("combine_platform_playtime", base.combine_platform_playtime),
        default_ach_sort=default_ach_sort,
        notification_mode=notification_mode,
        notification_position=notification_position,
        launch_mode=launch_mode,
        discord_rpc_enabled=_bool_field("discord_rpc_enabled", base.discord_rpc_enabled),
        discord_app_id=discord_app_id,
        screen_watcher_enabled=_bool_field("screen_watcher_enabled", base.screen_watcher_enabled),
        ra_username=ra_username,
        game_folders=game_folders,
    )


def save_user_settings(data_dir: Path, updates: Mapping[str, Any]) -> UserSettings:
    """Merge ``updates`` into current settings, validate, and write atomically."""
    current = load_user_settings(data_dir)
    merged = _coerce_settings(updates, base=current)
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / SETTINGS_FILENAME
    tmp = target.with_name(f".{SETTINGS_FILENAME}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(merged.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return merged
