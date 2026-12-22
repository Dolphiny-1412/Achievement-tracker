# Universal Portable Achievement Tracker

A launcher-independent, local-first PC & cross-platform game session and achievement hub that works for **any** game — Steam, PlayStation, Xbox / Game Pass, Epic Games, GOG Galaxy, emulators (`shadPS4`, `RPCS3`, RetroAchievements), standalone/offline installs, and delisted titles. Stores everything in a local SQLite database and runs either installed or straight from a USB drive (portable mode) with **zero third-party Python dependencies** on 64-bit Windows.

> See [docs/STATUS.md](docs/STATUS.md) for verified test results (`299` automated tests), live Windows verification notes, and known limitations.

## Highlights

- **Unified Cross-Platform Trophy & Achievement Hub**
  - Losslessly deduplicates identical achievements across platforms (PSN + Steam + Xbox + Epic + GOG) and multi-generation PS4/PS5 trophy stacks onto a single card, prioritizing PlayStation's official Platinum/Gold/Silver/Bronze trophy grading while displaying earned `✓` tags for every platform.
  - Automatically assigns rarity-derived trophy grades (**Gold `<10%`**, **Silver `<35%`**, **Bronze `>=35%`**) to ungraded Steam/PC achievements using synced global unlock rates.
  - **Auto-Earned PC Platinums & Base Game vs. DLC / Chapter Groups:** Splits games into collapsible **Base Game** and official **DLC / Chapter** sections (with per-section progress bars and quick filter chips) using PlayStation's official Trophy Groups API (inherited onto unified PSN+Steam cards). Completing 100% of verified Base Game non-Platinum achievements (`>= 5`) automatically unlocks the Base Game Platinum (`rule_derived`), triggering full Platinum XP, the `+250 XP` Mastery Bonus, and a grand Platinum celebration.
- **Sleek Local Dashboard (6 Built-In Themes, Zero External Requests)**
  - Searchable, filterable two-pane library sidebar with **Console / Device** filters (`PC`, `PS5`, `PS4`, `PS3`, `PS Vita`, `Xbox`, `Switch`, `Steam Deck`, `Mobile`, `Retro`), **Status** tags (`Playing`, `Completed`, `Backlog`, `On Hold`, `Dropped`), automatic **Game vs. App** separation, and **Hide / Unhide Games** (tuck unwanted titles & their achievements away from your profile, XP, and lists, with 1-click restore under **Library → Hidden**).
  - **Official HD Game Art & Hero Banners:** Fetches official `512×512` PS5 cover art, `616×353` Steam HD capsules, and `1920×620` Steam `library_hero.jpg` Game Page backdrops sized cleanly to each image's aspect ratio (plus a local **Set Cover Icon** image picker).
  - **Spoiler-Safe Hidden Achievements, Missable Warnings & Credited Unlock Guides:** Locked hidden achievements mask title, description, and artwork (`?`) with per-card & modal **Reveal Spoiler / Hide Spoiler** toggles, plain-English **"How earned"** provenance, progressive 3-tier spoiler-free hints (with portable JSON Hint Pack import/export), on-demand **Fetch Unlock Guide** caching (PowerPyx + automatic **Steam Community Achievement Guide** fallback with uploader attribution and automatic **Missable** badge tagging/filtering), and editable personal notes.
  - **Profile Level, XP, Gaming Recap & Live Celebrations:** Rarity-aware XP & rank progression (`Explorer` → `Grandmaster`), Pinned Trophy Showcase (up to 6 trophies), **Monthly & Yearly Gaming Recap** (This Month / This Year toggle + offline themed `960×540` **Share Recap Card PNG** export), Closest to 100% Mastery & Rarest Unlocks shelves, 90-day play activity heatmap, offline Canvas **Share Trophy Card (PNG)** export, tiered Web Audio dashboard fanfares (Bronze / Silver / Gold / extravagant Platinum particle burst), and pure-Win32 always-on-top desktop achievement overlay popups displaying real cached achievement artwork (via built-in Windows GDI+) with native tiered WAV chimes (even when the browser tab is closed).
  - **Windows System Tray & Auto-Start:** Pure-Win32 system tray host (`Launch in System Tray.vbs`) with a one-click **Start with Windows (System Tray)** toggle in *Manage & Sync*.

## Three-Layer Achievement Architecture

- **Layer 1 — Zero-Handle Session Tracking (100% Offline):** Automatic zero-handle Windows process/session tracking (`NtQuerySystemInformation`, zero `OpenProcess` calls across the OS) plus optional custom JSON rule sets (`--rules`). Works for every PC game with no account, internet, or API key.
- **Layer 2 — Connectors & Local File Watchers:**
  - Loopback-only TCP NDJSON connector protocol (`127.0.0.1`, per-session 256-bit token, automatic `<data_dir>/runtime-connector.json` discovery) with a zero-dependency Python SDK (`sdk/python_connector_client.py`) and runnable fake test game (`fixtures/test_game.py`).
  - General-purpose declarative local file & AppID-folder watchers (`watchers.json`, hot-reloaded live from *Manage & Sync* or any Game Page's **Link Achievement File** button) supporting `.json`, `.ini` (both per-section & flat `KEY=1`/timestamp), and `.txt` state files with live progress counter extraction (`CurProgress`/`MaxProgress`), optional install-folder scanning, automatic game-exit catch-up sync, and native Windows tiered trophy chimes even when the browser tab is closed.
- **Layer 3 — Read-Only Platform & Emulator Importers + Offline Icon Cache:**
  - **Keyless offline readers (no API key, no internet):** Local Steam `appcache/stats/*.bin` reader (`import-steam-local`, auto-syncs on Steam game exit and works on Private profiles), local **GOG Galaxy** SQLite reader (`import-gog-local`), **shadPS4** PS4 `TROP.XML` + icon importer/watcher (`import-shadps4`), and **RPCS3** PS3 `TROPCONF.SFM` / `TROPUSR.DAT` importer/watcher (`import-rpcs3`).
  - **Optional online adapters (strictly read-only, disabled by default; secrets stored only in Windows Credential Manager or env vars):** Steam Web API + full-library catalog matching + hidden-description & global rarity backfill, PlayStation Network (Trophy v1 OAuth, official Base Game vs. DLC/Chapter groups, offline `--from-json`, 1-click PlayStation Store + friends/handle auto-resolution, and bulk **Auto-Match PSN Trophies**), RetroAchievements, Vanguard-safe VALORANT match stats, and HoYoLAB Zenless Zone Zero Battle Chronicle summary.
  - **Offline local icon cache:** Validates raster magic bytes (PNG/JPEG/WebP/GIF — rejects SVG/HTML), enforces a 2 MiB cap, caches locally in `<data_dir>/cache/icons/`, and serves under strict CSP (`img-src 'self'`).

## Non-Negotiable Rules & Security

- **Never awards official platform achievements.** Every unlock records honest provenance (`source`, `verification_level`, `origin`). Manual `self_reported` unlocks always earn `0 XP` and never count toward Mastery or auto-earned Platinums.
- **No DRM bypass, no cracks, no anti-cheat evasion, no code injection, no memory writing.**
- **Zero-handle Windows detection + anti-cheat blocklist:** On 64-bit Windows, `WindowsSnapshotProcessProvider` uses `NtQuerySystemInformation` with **zero `OpenProcess` calls** and skips even per-PID path queries for known anti-cheat titles/services (Vanguard/VALORANT, Easy Anti-Cheat, BattlEye, Fortnite, etc.).
- **Security by default:** Loopback-only servers (`127.0.0.1`), `Host`-header allowlist, strict CSP (`default-src 'none'`, `form-action 'none'`, zero inline `<script>`/`style=`, zero external browser requests, `textContent`-only DOM), CSRF tokens on all dashboard actions, plugins disabled by default, no secrets in git or SQLite.

## Quick Start

### Option A: Standalone Windows Portable Bundle (Zero Python Install)

1. Download `AchievementTracker-Portable-win64.zip` from [GitHub Releases](https://github.com/Dolphiny-1412/Achievement-tracker/releases) (or build your own locally with `achievement-tracker build-portable ... --embed-python-zip ... --zip`).
2. Extract anywhere — including onto a USB stick.
3. Double-click **`Launch Achievement Tracker.bat`** to start the monitor, connector, and browser dashboard (`http://127.0.0.1:8765/`), or **`Launch in System Tray.vbs`** to run silently in your Windows system tray.
4. Open **Manage & Sync** to scan Steam / Epic / Xbox / custom folders, sync local Steam & GOG achievements offline, or enable optional PSN / Steam / RetroAchievements plugins.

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
rem Auto-discover games offline (Steam, Epic v1 & v2, Xbox / Game Pass, Ubisoft Connect, Battle.net, GOG, Riot, or custom folders)
achievement-tracker scan --steam --epic --xbox --ubisoft --battlenet --gog --riot --add --by-folder
achievement-tracker scan --folder "D:\Games" --add --by-folder

rem Offline keyless importers (Steam local cache, GOG Galaxy, shadPS4, RPCS3)
achievement-tracker import-steam-local --all --cache-icons
achievement-tracker import-gog-local
achievement-tracker import-shadps4 --dir "C:\shadPS4\user\game_data" --watch
achievement-tracker import-rpcs3 --dir "D:\Emulators\RPCS3" --watch

rem Optional read-only online sync (disabled by default; secrets saved in Windows Credential Manager)
achievement-tracker plugin enable psn
achievement-tracker secret set psn_npsso
achievement-tracker import-psn --cache-icons

rem Backfill Steam catalogs, global unlock rarity %, hidden flags & descriptions, and HD game art
achievement-tracker match-steam-catalog --sync-schemas --cache-icons
achievement-tracker sync-rarity
achievement-tracker sync-metadata
achievement-tracker sync-game-icons --force
achievement-tracker sync-icons

rem Profile score, Windows system tray & startup toggle
achievement-tracker score
achievement-tracker tray
achievement-tracker startup enable

rem Safe online SQLite backup, restore, export & USB drive relocation
achievement-tracker backup
achievement-tracker export backup.json
achievement-tracker relocate-drive D E

rem Build a portable USB folder (+ optional standalone .zip + .sha256)
achievement-tracker build-portable dist\AchievementTracker-Portable --include-data --include-icons --zip
```

## Integrating with Existing Launchers & Tools

- **Read-only Integration API (`/api/v1`):** `GET /api/v1/health`, `GET /api/v1/games` (filterable by `?platform=steam&external_id=...` or `?name=...`), `GET /api/v1/games/<id>/achievements`, `GET /api/v1/events?since=<iso>`, and deep-linking via `http://127.0.0.1:8765/?game=<id>`.
- **Playnite plugin:** Ready-to-drop Generic Extension under `integrations/playnite/`.
- **Heroic / Lutris / custom launcher hook:** `integrations/heroic/after_game_hook.bat`.
- Full details: [docs/architecture/03-integrations-and-distribution.md](docs/architecture/03-integrations-and-distribution.md).

## Project Layout

| Path | Purpose |
|---|---|
| `src/achievement_tracker/` | Core package (pure Python stdlib runtime on 64-bit Windows, SQLite schema v17) |
| `tests/` | Automated test suite (`299` tests via `pytest`) |
| `integrations/` | Playnite bridge & Heroic/custom launcher hooks |
| `sdk/` | Layer 2 connector client SDK & external plugin example |
| `fixtures/` | Runnable fake test game for Layer 2 connector protocol |
| `docs/` | Architecture docs, threat models, feasibility research & `STATUS.md` |

## License

MIT. See [LICENSE](LICENSE).
