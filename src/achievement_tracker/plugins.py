"""Plugin manifest validation, disabled-by-default state, and out-of-process execution.

Security rules:
* **Disabled by default:** every plugin (built-in or external) must be
  explicitly enabled by the user in ``<data_dir>/plugins.json`` before it runs.
* **Explicit permissions:** every plugin declares a closed set of permissions
  in its manifest (for example ``network:steam``, ``network:retroachievements``,
  ``read_files``). Unknown permissions are rejected.
* **Out-of-process isolation for external/untrusted plugins:** external plugins
  run in a child process with a stripped environment, a strict timeout, a
  256 KiB output limit, and strict JSON validation of every returned achievement.
  External plugins never receive a SQLite connection or unrelated API keys.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .timeutil import from_iso

MANIFEST_SCHEMA_VERSION = 1
MAX_SUBPROCESS_OUTPUT_BYTES = 256 * 1024
DEFAULT_SUBPROCESS_TIMEOUT = 15.0

VALID_PERMISSIONS = frozenset(
    {
        "network:steam",
        "network:retroachievements",
        "network:psn",
        "network:valorant",
        "network:hoyolab",
        "network:xbox",
        "read_files",
    }
)
VALID_TRUST_LEVELS = frozenset({"builtin", "external"})
VALID_ADAPTER_SOURCES = frozenset({"platform_import", "emulator", "game_connector", "community"})
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "id",
        "name",
        "version",
        "description",
        "source",
        "permissions",
        "trust",
        "entrypoint",
    }
)


class PluginError(RuntimeError):
    """Base error for plugin manifest, state, or execution failures."""


class PluginManifestError(PluginError, ValueError):
    """A plugin manifest is malformed or requests unsupported permissions."""


class PluginDisabledError(PluginError):
    """Attempted to run a plugin that has not been explicitly enabled."""


@dataclass(frozen=True)
class PluginManifest:
    id: str
    name: str
    version: str
    description: str
    source: str  # "platform_import" | "emulator" | "game_connector" | "community"
    permissions: frozenset[str]
    trust: str  # "builtin" | "external"
    entrypoint: str | None = None  # relative script path for external plugins
    base_dir: Path | None = None


@dataclass(frozen=True)
class ImportedAchievement:
    """One achievement definition + optional unlock returned by a Layer 3/2 adapter."""

    key: str
    title: str
    description: str | None
    achieved: bool
    unlocked_at: datetime | None = None
    payload: dict[str, Any] | None = None
    platform: str | None = None
    grade: str | None = None  # "bronze" | "silver" | "gold" | "platinum" | None
    icon_url: str | None = None
    icon_locked_url: str | None = None
    is_hidden: bool = False
    rarity_percent: float | None = None
    progress_current: float | None = None
    progress_target: float | None = None
    progress_unit: str | None = None
    group_id: str | None = None
    group_name: str | None = None
    is_dlc: bool = False


# -- Built-in adapter manifests (disabled by default!) ------------------------

BUILTIN_MANIFESTS: dict[str, PluginManifest] = {
    "steam": PluginManifest(
        id="steam",
        name="Steam Web API (Read-Only)",
        version="1.0.0",
        description="Read-only import of Steam achievements and icons via GetSchemaForGame and GetPlayerAchievements.",
        source="platform_import",
        permissions=frozenset({"network:steam"}),
        trust="builtin",
    ),
    "retroachievements": PluginManifest(
        id="retroachievements",
        name="RetroAchievements Web API (Read-Only)",
        version="1.0.0",
        description="Read-only import of RetroAchievements unlocks and badges via API_GetGameInfoAndUserProgress.",
        source="emulator",
        permissions=frozenset({"network:retroachievements"}),
        trust="builtin",
    ),
    "psn": PluginManifest(
        id="psn",
        name="PlayStation Network Trophies (Read-Only, Unofficial NPSSO)",
        version="1.0.0",
        description="Read-only import of PS3/PS4/PS5 trophies, grades, and icons using a user-supplied NPSSO token.",
        source="platform_import",
        permissions=frozenset({"network:psn"}),
        trust="builtin",
    ),
    "valorant": PluginManifest(
        id="valorant",
        name="VALORANT Match Stats (Read-Only, HenrikDev API)",
        version="1.0.0",
        description="100% Vanguard-safe read-only web sync of VALORANT PC match stats to track VALORANT's trophies locally.",
        source="platform_import",
        permissions=frozenset({"network:valorant"}),
        trust="builtin",
    ),
    "hoyolab": PluginManifest(
        id="hoyolab",
        name="HoYoLAB Battle Chronicle (Read-Only, ZZZ / Genshin / HSR)",
        version="1.1.0",
        description="100% anti-cheat-safe read-only web sync of Zenless Zone Zero, Genshin Impact, and Honkai: Star Rail Battle Chronicle summary stats.",
        source="platform_import",
        permissions=frozenset({"network:hoyolab"}),
        trust="builtin",
    ),
    "xbox": PluginManifest(
        id="xbox",
        name="Xbox / PC Game Pass Achievements (Read-Only, OpenXBL)",
        version="1.0.0",
        description="Read-only import of Xbox / PC Game Pass achievements, Gamerscore, rarity, and icons via OpenXBL using a user-supplied API key.",
        source="platform_import",
        permissions=frozenset({"network:xbox"}),
        trust="builtin",
    ),
}


# -- Manifest parsing & validation --------------------------------------------


def parse_manifest(data: Any, *, base_dir: Path | None = None) -> PluginManifest:
    if not isinstance(data, Mapping):
        raise PluginManifestError("plugin manifest must be a JSON object")
    extra = set(data.keys()) - _MANIFEST_KEYS
    if extra:
        raise PluginManifestError(f"unknown manifest field(s): {sorted(extra)}")
    ver = data.get("schema_version")
    if isinstance(ver, bool) or ver != MANIFEST_SCHEMA_VERSION:
        raise PluginManifestError(
            f"unsupported manifest schema_version {ver!r} (expected {MANIFEST_SCHEMA_VERSION})"
        )
    pid = data.get("id")
    if not isinstance(pid, str) or not _PLUGIN_ID_RE.match(pid):
        raise PluginManifestError("plugin id must be 2-64 lowercase chars (a-z, 0-9, -, _)")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise PluginManifestError("plugin name must be a non-empty string")
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise PluginManifestError("plugin version must be a non-empty string")
    desc = data.get("description") or ""
    if not isinstance(desc, str):
        raise PluginManifestError("plugin description must be a string")
    source = data.get("source")
    if source not in VALID_ADAPTER_SOURCES:
        raise PluginManifestError(
            f"plugin source must be one of {sorted(VALID_ADAPTER_SOURCES)}, got {source!r}"
        )
    trust = data.get("trust", "external")
    if trust not in VALID_TRUST_LEVELS:
        raise PluginManifestError(f"plugin trust must be 'builtin' or 'external', got {trust!r}")

    raw_perms = data.get("permissions")
    if not isinstance(raw_perms, list) or not all(isinstance(p, str) for p in raw_perms):
        raise PluginManifestError("plugin permissions must be a list of strings")
    unknown_perms = set(raw_perms) - VALID_PERMISSIONS
    if unknown_perms:
        raise PluginManifestError(f"unsupported permission(s): {sorted(unknown_perms)}")

    entrypoint = data.get("entrypoint")
    if trust == "external":
        if not isinstance(entrypoint, str) or not entrypoint.strip():
            raise PluginManifestError("external plugin must declare a relative entrypoint script")
        ep = Path(entrypoint)
        if ep.is_absolute() or ".." in ep.parts:
            raise PluginManifestError("plugin entrypoint must be a safe relative path without '..'")
    elif entrypoint is not None and not isinstance(entrypoint, str):
        raise PluginManifestError("entrypoint must be a string or null")

    return PluginManifest(
        id=pid,
        name=name.strip(),
        version=version.strip(),
        description=desc.strip(),
        source=source,
        permissions=frozenset(raw_perms),
        trust=trust,
        entrypoint=entrypoint.strip() if isinstance(entrypoint, str) else None,
        base_dir=base_dir,
    )


def load_manifest_file(path: str | Path) -> PluginManifest:
    target = Path(path).resolve()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PluginManifestError(f"could not read plugin manifest {target}: {exc}") from exc
    return parse_manifest(data, base_dir=target.parent)


def discover_plugins(plugins_dir: Path | None = None) -> dict[str, PluginManifest]:
    """Return all built-in plugins plus any valid external manifests in ``plugins_dir``."""
    found = dict(BUILTIN_MANIFESTS)
    if plugins_dir is not None and plugins_dir.is_dir():
        for manifest_path in sorted(plugins_dir.glob("*/manifest.json")):
            manifest = load_manifest_file(manifest_path)
            if manifest.id in found:
                raise PluginManifestError(f"duplicate plugin id {manifest.id!r}")
            found[manifest.id] = manifest
    return found


# -- Disabled-by-default enablement state (<data_dir>/plugins.json) -----------


def _state_file(data_dir: Path) -> Path:
    return data_dir / "plugins.json"


def load_enabled_plugins(data_dir: Path) -> set[str]:
    """Return plugin IDs explicitly enabled by the user (empty set by default)."""
    path = _state_file(data_dir)
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PluginError(f"corrupt plugin state file {path}: {exc}") from exc
    enabled = data.get("enabled", [])
    if not isinstance(enabled, list) or not all(isinstance(x, str) for x in enabled):
        raise PluginError(f"invalid plugin state format in {path}")
    return set(enabled)


def set_plugin_enabled(data_dir: Path, plugin_id: str, enabled: bool) -> set[str]:
    current = load_enabled_plugins(data_dir)
    if enabled:
        current.add(plugin_id)
    else:
        current.discard(plugin_id)
    path = _state_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"enabled": sorted(current)}, indent=2) + "\n", encoding="utf-8")
    return current


def require_plugin_enabled(
    manifest: PluginManifest,
    *,
    data_dir: Path,
    required_permission: str | None = None,
) -> None:
    """Enforce disabled-by-default and explicit manifest permission checks."""
    if manifest.id not in load_enabled_plugins(data_dir):
        raise PluginDisabledError(
            f"plugin {manifest.id!r} is disabled by default; enable it with: "
            f"achievement-tracker plugin enable {manifest.id}"
        )
    if required_permission is not None and required_permission not in manifest.permissions:
        raise PluginManifestError(
            f"plugin {manifest.id!r} does not declare required permission {required_permission!r}"
        )


# -- Out-of-process runner for external/untrusted plugins ---------------------


def _validate_imported_items(raw: Any) -> list[ImportedAchievement]:
    if not isinstance(raw, Mapping):
        raise PluginError("plugin output must be a JSON object")
    items = raw.get("achievements")
    if not isinstance(items, list):
        raise PluginError("plugin output must contain an 'achievements' list")
    out: list[ImportedAchievement] = []
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise PluginError(f"achievement[{idx}] must be an object")
        key = item.get("key")
        title = item.get("title")
        if not isinstance(key, str) or not key.strip():
            raise PluginError(f"achievement[{idx}].key must be a non-empty string")
        if not isinstance(title, str) or not title.strip():
            raise PluginError(f"achievement[{idx}].title must be a non-empty string")
        desc = item.get("description")
        if desc is not None and not isinstance(desc, str):
            raise PluginError(f"achievement[{idx}].description must be a string or null")
        achieved = item.get("achieved", False)
        if not isinstance(achieved, bool):
            raise PluginError(f"achievement[{idx}].achieved must be a boolean")
        unlocked_at: datetime | None = None
        raw_ts = item.get("unlocked_at")
        if raw_ts is not None:
            if not isinstance(raw_ts, str):
                raise PluginError(f"achievement[{idx}].unlocked_at must be an ISO UTC string or null")
            try:
                unlocked_at = from_iso(raw_ts)
            except ValueError as exc:
                raise PluginError(f"achievement[{idx}].unlocked_at invalid: {exc}") from exc
        payload = item.get("payload")
        if payload is not None and not isinstance(payload, dict):
            raise PluginError(f"achievement[{idx}].payload must be an object or null")
        out.append(
            ImportedAchievement(
                key=key.strip(),
                title=title.strip(),
                description=desc.strip() if isinstance(desc, str) and desc.strip() else None,
                achieved=achieved,
                unlocked_at=unlocked_at,
                payload=dict(payload) if payload else {},
            )
        )
    return out


def run_external_plugin(
    manifest: PluginManifest,
    request_payload: Mapping[str, Any],
    *,
    data_dir: Path,
    timeout: float = DEFAULT_SUBPROCESS_TIMEOUT,
) -> list[ImportedAchievement]:
    """Run an enabled external plugin out-of-process and validate its JSON output."""
    require_plugin_enabled(manifest, data_dir=data_dir)
    if manifest.trust != "external" or not manifest.entrypoint or manifest.base_dir is None:
        raise PluginError(f"plugin {manifest.id!r} is not a runnable external plugin")

    script = (manifest.base_dir / manifest.entrypoint).resolve()
    base = manifest.base_dir.resolve()
    if base not in script.parents or not script.is_file():
        raise PluginManifestError(f"plugin entrypoint escapes plugin directory or is missing: {script}")

    # Strip environment so ambient secrets (STEAM_API_KEY, etc.) are never leaked.
    safe_env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "PYTHONUTF8")
        if k in os.environ
    }
    safe_env["PYTHONNOUSERSITE"] = "1"

    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(script)],
            input=json.dumps(dict(request_payload)).encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            env=safe_env,
            cwd=str(base),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PluginError(f"plugin {manifest.id!r} timed out after {timeout}s") from exc

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise PluginError(f"plugin {manifest.id!r} exited with code {proc.returncode}: {err}")
    if len(proc.stdout) > MAX_SUBPROCESS_OUTPUT_BYTES:
        raise PluginError(f"plugin {manifest.id!r} output exceeded {MAX_SUBPROCESS_OUTPUT_BYTES} bytes")

    try:
        decoded = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginError(f"plugin {manifest.id!r} returned invalid JSON: {exc}") from exc

    return _validate_imported_items(decoded)
