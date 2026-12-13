# Integrations & Standalone Distribution

Last updated: 2026-12-13

This document describes how **Universal Portable Achievement Tracker** works both:
1. **Integrated** alongside existing PC launchers and tools (Playnite, Heroic, Steam, OBS, mods), and
2. **Standalone** as a downloadable, self-contained Windows portable bundle (zero Python install required).

---

## 1. Local Read-Only Integration API (`/api/v1`)

When `achievement-tracker serve` is running (loopback-only `127.0.0.1:8765`, `Host`-header allowlisted, read-only `GET`), any local launcher plugin, script, or overlay can query:

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/health` | Liveness, tracker version, `mode` (`installed` / `portable`), and active `connector_port` (or `null`). Never exposes secrets or connector tokens. |
| `GET /api/v1/games` | All games with `external_ids` (`steam`, `psn`, `epic`, `retroachievements`), `playtime_seconds`, `session_count`, `unlock_count`, `achievement_total`, `completion_percent`, `playing_now`, and `last_played`. Supports filters: `?platform=steam&external_id=4115450` and `?name=zelda`. |
| `GET /api/v1/games/<id>/achievements` | Full unlocked + locked achievement/trophy catalog for one game with provenance (`source`, `verification_level`, `origin`), `grade`, `platform`, and local `/api/icons/...` URLs. |
| `GET /?game=<id>` | Deep-links directly to that game's Achievements tab in the dashboard UI. |

### Security invariants
- Loopback-only (`127.0.0.1`), `Host`-header allowlist against DNS rebinding.
- Strictly read-only on `/api/v1/*`.
- Never writes official platform achievements and never exposes credentials or connector tokens over HTTP.

---

## 2. Launcher Integration Bridges

### Playnite (included under `integrations/playnite/`)
1. Copy `integrations/playnite/` into `%APPDATA%\Playnite\Extensions\UniversalAchievementTracker_Bridge\`.
2. Restart Playnite and start the tracker (`Launch Achievement Tracker.bat` or `achievement-tracker serve --with-monitor`).
3. Right-click any game in Playnite → **Achievement Tracker**:
   - **Open in Achievement Tracker** — looks up the game by Steam AppID or title via `/api/v1/games` and opens `http://127.0.0.1:8765/?game=<id>`.
   - **Show Achievement Summary** — shows tracked playtime, sessions, unlocks/total, and completion percentage.

### Heroic Games Launcher / Lutris / Custom Launchers
- Point your launcher's **Post-exit / After-game script** to `integrations/heroic/after_game_hook.bat` (or call `achievement-tracker evaluate` directly) so Layer 1 rules evaluate immediately when a game closes.
- To register games installed via Heroic or custom directories, run `achievement-tracker scan --folder "<your games dir>" --add --by-folder`.

### In-Game Mods & Layer 2 Connectors
- Start the tracker with `achievement-tracker serve --with-monitor --with-connector` (which `Launch Achievement Tracker.bat` does by default).
- The connector writes a per-session, owner-only discovery file at `<data_dir>/runtime-connector.json` containing `{ "host": "127.0.0.1", "port": 8766, "token": "...", "protocol_version": 1 }` and deletes it cleanly on exit.
- Mods (such as a BepInEx plugin or `sdk/python_connector_client.py`) read `runtime-connector.json` and send newline-delimited JSON events over loopback TCP (see `docs/architecture/02-connector-protocol.md`).

---

## 3. Standalone Downloadable Windows Bundle

Because the 64-bit Windows runtime (SQLite, HTTP dashboard, TCP connector, zero-handle `WindowsSnapshotProcessProvider`, Windows PE reader, Windows Credential Manager, and Layer 3 adapters) uses **only the Python standard library**, packaging a standalone Windows release requires zero compiled wheels:

```bat
achievement-tracker build-portable dist\AchievementTracker-Portable ^
  --embed-python-zip path\to\python-3.13.x-embed-amd64.zip ^
  --zip
```

This produces:
- `dist\AchievementTracker-Portable\` — ready-to-run folder (`Launch Achievement Tracker.bat`, `achievement-tracker.bat`, `portable.flag`, `runtime\python.exe`, `app\`, `data\`)
- `dist\AchievementTracker-Portable.zip` — single downloadable archive for GitHub Releases
- `dist\AchievementTracker-Portable.zip.sha256` — SHA-256 verification checksum

### Automated GitHub Releases
Tagging a version (e.g. `git tag v0.2.0 && git push origin v0.2.0`) triggers `.github/workflows/release-portable.yml`, which runs the full `pytest` suite on Windows, downloads the official Python 3.13 embeddable package from `python.org`, builds `AchievementTracker-Portable-win64.zip` + `.sha256`, and attaches both to the GitHub Release.
