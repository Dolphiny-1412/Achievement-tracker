# Universal Portable Achievement Tracker

A launcher-independent, local-first PC game session and achievement tracker that works for **any** PC game — including offline games, delisted games, non-Steam installs, and games with no official achievements. Stores everything in a local SQLite database and runs either installed or straight from a USB drive (portable mode).

> See [docs/STATUS.md](docs/STATUS.md) for verified test results, live Windows verification notes, and known limitations.

## Three-Layer Achievement Model

- **Layer 1 (Works for every game, 100% offline):** Automatic zero-handle Windows process/session tracking plus declarative JSON rule achievements (`First Launch`, `1h`, `10h`, `5 Sessions`, `3-Day` & `7-Day` streaks, global milestones). No account, no internet, no API key.
- **Layer 2 (Per-game connectors):** Versioned loopback-only TCP protocol (`127.0.0.1` + per-session 256-bit token + automatic `<data_dir>/runtime-connector.json` discovery) for game mods, save/log readers, or custom tools. Includes a zero-dependency Python SDK (`sdk/python_connector_client.py`) and runnable fake test game (`fixtures/test_game.py`).
- **Layer 3 (Optional read-only imports + offline icon cache):**
  - **Keyless offline Steam reader** (`import-steam-local`): reads Steam's local `appcache/stats/*.bin` cache with **no API key**, no network, and works even on Private profiles.
  - **Optional online adapters** (strictly read-only, disabled by default, secrets stored only in Windows Credential Manager or env vars): Steam Web API, PlayStation Network (Trophy v1 + offline `--from-json`), and RetroAchievements.
  - **Offline local icon cache:** validates raster magic bytes (PNG/JPEG/WebP/GIF — rejects SVG/HTML), serves icons locally under strict CSP (`img-src 'self'`), and unifies cross-progression games (such as *Zenless Zone Zero* on PC + PS5) under a single game entry while keeping every source clearly labeled.

## Non-Negotiable Rules & Security

- **Never awards official platform achievements.** Every achievement records provenance (`source`, `verification_level`, `origin`) and keeps tracker-native unlocks strictly separate from official imports.
- **No DRM bypass, no cracks, no anti-cheat evasion, no code injection, no memory writing.**
- **Zero-handle Windows detection + anti-cheat blocklist:** On 64-bit Windows, the default `WindowsSnapshotProcessProvider` uses `NtQuerySystemInformation` with **zero `OpenProcess` calls across the entire OS**, and skips even per-PID path queries for known anti-cheat titles/services (Vanguard/VALORANT, Easy Anti-Cheat, BattlEye, Fortnite, etc.).
- **Security by default:** Loopback-only servers (`127.0.0.1`), Host-header allowlist, strict CSP (`form-action 'none'`, zero external requests, `textContent`-only DOM), CSRF tokens on all dashboard actions, plugins disabled by default, no secrets in git or SQLite.

## Quick Start

### Option A: Standalone Windows Portable Bundle (Zero Python Install)
1. Download `AchievementTracker-Portable-win64.zip` from [GitHub Releases](https://github.com/Dolphiny-1412/Achievement-tracker/releases) (or build your own locally with `achievement-tracker build-portable ... --embed-python-zip ... --zip`).
2. Extract anywhere — including onto a USB stick.
3. Double-click **`Launch Achievement Tracker.bat`** to start the monitor, connector, and browser dashboard (`http://127.0.0.1:8765/`).
4. Open the **Manage** tab to scan Steam / Epic / custom folders and sync local Steam achievements with one click.

Because `portable.flag` sits next to the launcher, all data (`tracker.db`, backups, cached icons) stays inside the bundle's `data\` folder.

### Option B: From Source (Developer Setup — Windows 10/11, Python 3.12+)

```bat
git clone https://github.com/Dolphiny-1412/Achievement-tracker.git
cd Achievement-tracker
python -m venv .venv
.venv\Scripts\activate.bat
pip install -e ".[dev]"
pytest -q
```

Start the live monitor + local browser dashboard:
```bat
achievement-tracker serve --with-monitor
```

## Common CLI Commands

```bat
rem Auto-discover games offline (Steam, Epic v1 & v2, or any custom folder)
achievement-tracker scan --steam --add --by-folder
achievement-tracker scan --epic --add --by-folder
achievement-tracker scan --folder "D:\Games" --add --by-folder

rem Import Steam achievements offline with ZERO API key (reads local Steam cache)
achievement-tracker import-steam-local --all --cache-icons

rem Evaluate Layer 1 rules and view unlocks
achievement-tracker evaluate
achievement-tracker achievements

rem Optional read-only online sync (disabled by default; secrets saved in Windows Credential Manager)
achievement-tracker plugin enable psn
achievement-tracker secret set psn_npsso
achievement-tracker import-psn --cache-icons

rem Safe online SQLite backup, restore, export & USB drive relocation
achievement-tracker backup
achievement-tracker export backup.json
achievement-tracker relocate-drive D E

rem Build a portable USB folder (+ optional standalone .zip + .sha256)
achievement-tracker build-portable dist\AchievementTracker-Portable --include-data --include-icons --zip
```

## Integrating with Existing Launchers & Tools

- **Read-only Integration API (`/api/v1`):** `GET /api/v1/health`, `GET /api/v1/games` (filterable by `?platform=steam&external_id=...` or `?name=...`), `GET /api/v1/games/<id>/achievements`, and deep-linking via `http://127.0.0.1:8765/?game=<id>`.
- **Playnite plugin:** Ready-to-drop Generic Extension under `integrations/playnite/`.
- **Heroic / Lutris / custom launcher hook:** `integrations/heroic/after_game_hook.bat`.
- Full details: [docs/architecture/03-integrations-and-distribution.md](docs/architecture/03-integrations-and-distribution.md).

## Project Layout

| Path | Purpose |
|---|---|
| `src/achievement_tracker/` | Core package (pure Python stdlib runtime on 64-bit Windows) |
| `tests/` | Automated test suite (`pytest`) |
| `integrations/` | Playnite bridge & Heroic/custom launcher hooks |
| `sdk/` | Layer 2 connector client SDK & external plugin example |
| `fixtures/` | Runnable fake test game for Layer 2 connector protocol |
| `docs/` | Architecture docs, threat models, feasibility research & `STATUS.md` |

## License

MIT. See [LICENSE](LICENSE).
