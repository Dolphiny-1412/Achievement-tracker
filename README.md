# Universal Portable Achievement Tracker

A launcher-independent, local-first PC & cross-platform game session and achievement hub that works for **any** game — Steam, PlayStation (PS3/PS4/PS5), Xbox / PC Game Pass, Epic Games, GOG Galaxy, Ubisoft Connect, Battle.net, Riot, emulators (`shadPS4`, `RPCS3`, RetroAchievements), standalone/offline installs, and delisted titles.

Everything lives in a local SQLite database (`schema v22`) with **zero third-party Python dependencies** on 64-bit Windows, available both as a **one-click Windows Setup Wizard (`AchievementTracker-Setup.exe`)** and a **standalone Portable USB ZIP**.

> See [docs/STATUS.md](docs/STATUS.md) for verified test results (`349` automated tests), live Windows verification notes, and known limitations.

## Highlights

- **Native Windows Desktop Experience**
  - **One-Click Windows Setup Wizard (`AchievementTracker-Setup.exe`):** Per-user install (`%LOCALAPPDATA%\Programs\AchievementTracker`, zero UAC/admin prompt), Desktop & Start Menu shortcuts, optional Start with Windows, safe in-place upgrades that keep your data, and a clean `Uninstall.exe` registered in Windows Installed Apps.
  - **Native `AchievementTracker.exe` Launcher & First-Run Setup Wizard:** Launches cleanly in a dedicated Desktop App Window (or normal browser tab) with zero console flash.
  - **Self-Reloading & Self-Healing Background System Tray:** Silently tracks games in the background, automatically reloads after updates, recovers cleanly from Windows sleep/hibernation and Explorer restarts, and monitors its own background threads.
  - **Native Win32 Desktop Overlay Popups & Sound Packs:** Always-on-top trophy unlock overlays displaying real cached achievement artwork (via built-in GDI+), 5 built-in sound packs (`Classic`, `PlayStation`, `Xbox`, `Retro`, `Soft`), a `0–100%` volume slider, and custom `.wav` upload support for unlocks & Platinums.

- **Unified Cross-Platform Trophy & Achievement Hub**
  - **Lossless Cross-Platform Deduplication & Auto-Merge:** Collapses identical achievements across PSN + Steam + Xbox + GOG + local saves (and PS4/PS5 stacks) onto one card, automatically merges duplicate game entries safely (with 1-click **Undo Last Merge**), and supports manual **Wrong Match? Unlink Store** when a standalone game collides with a same-named store title.
  - **Rarity-Aware Trophy Grading, XP & Auto-Earned PC Platinums:** Assigns rarity-based grades (**Gold `<10%`**, **Silver `<35%`**, **Bronze `>=35%`**) to ungraded Steam/PC achievements, splits games into collapsible **Base Game** and official **DLC / Chapter** groups, and automatically awards a game's Base Game Platinum (`rule_derived`) when 100% of verified Base Game non-Platinum achievements (`>= 5`) are earned.
  - **Live Cross-Device Now Playing & Combined Playtime:** Shows active PC games and live PS5/PS4/Steam console sessions (`playing <Game> on PS5`), combines PC sessions with monotonic Steam, PSN, and save-file playtime counters (strictly never drops), and supports optional local **Discord Rich Presence**.

- **Playthrough Replay Runs, Ratings & Social Comparison**
  - **Replay Runs:** Re-unlock achievements from `0%` on NG+ / challenge runs (with live popups & auto-Platinum inside the run) while keeping permanent **All-Time** unlocks, Platinum, and XP 100% intact. Includes an automatic safeguard so loading an old completed save file never spills pre-existing flags into a fresh Replay Run.
  - **Personal Game Ratings (`1–10`) & Notes:** Rate any game (`★ X/10`), sort your library by rating, keep personal notes on the Game Page, and see side-by-side ratings in Friend Compare.
  - **Zero-Account Friend Compare:** Export a sanitized Profile Snapshot JSON (zero passwords, tokens, local paths, or hidden games) and compare Level, XP, Platinums, mutual games, and ratings side-by-side with friends.
  - **Collections, Trophy Hunter Planner, Timeline & Analytics:** Custom game collections, **Almost Platinum (1–5 Left)** shelf, **Currently Hunting** targets with Missable warnings & Suggested Next picks, chronological **Timeline** tab, **Profile Stats & Charts** (12-month unlock bar chart, streaks, device breakdown), **Monthly/Yearly Gaming Recap** with offline PNG card export, **6 Themes + Custom Accent Color**, and **Hide / Unhide Games**.

- **Direct Unencrypted Save Trackers & Opt-In Offline Screen Watcher**
  - **12 Built-In Direct Read-Only Save Trackers:** *Elden Ring* (vanilla `.sl2` & Seamless Co-op `.co2` across all 42 achievements + Legendary item counters), *Stardew Valley*, *Vampire Survivors*, *Cuphead*, *Celeste*, *Minecraft: Java Edition*, *Balatro*, *Undertale*, *Subnautica*, *Risk of Rain 2*, *Slay the Spire*, and *Brotato*.
  - **General-Purpose Unencrypted Save-Flag Scanner & Permission-Gated PC Scan:** Automatically reads matching flags & tiered counters from unencrypted JSON, Base64 GameMaker JSON, INI, and XML saves, plus a permission-gated **Scan PC for Achievement Files** tool for local `achievements.(json|ini|txt)` files.
  - **Opt-In Offline Windows Screen Watcher (Beta):** Off by default, 100% local in RAM via Windows 10/11's built-in `Windows.Media.Ocr` (zero screenshots saved, zero internet, zero game-process handles). Catches on-screen achievement popups (Epic, Ubisoft, EA, PlayStation PC, Steam, indie toasts) and declarative visual milestone banners (built-in *ELDEN RING NIGHTREIGN* Nightlords + custom user triggers), and feeds directly into active Replay Runs.

## Three-Layer Architecture

- **Layer 1 — Zero-Handle Session Tracking (100% Offline):** `WindowsSnapshotProcessProvider` (`NtQuerySystemInformation` — **zero `OpenProcess` calls across the OS**) + anti-cheat process blocklist (Vanguard/VALORANT, Easy Anti-Cheat, BattlEye, Fortnite, etc.) + automatic game discovery across Steam, Epic v1/v2, Xbox/Game Pass, Ubisoft Connect, Battle.net, GOG, Riot, and custom/randomly named folders.
- **Layer 2 — Connectors, Save Readers & Visual Watchers:** Loopback-only TCP NDJSON connector (`127.0.0.1`, per-session 256-bit token, Python SDK in `sdk/`), declarative local file/AppID watchers (`watchers.json`), 12 direct save-file readers + generic unencrypted save-flag scanner, and the opt-in offline Screen Watcher.
- **Layer 3 — Read-Only Platform & Emulator Importers + Offline Icon Cache:**
  - **Keyless offline readers:** Local Steam `appcache/stats/*.bin` (strictly scoped to the active Steam account), local **GOG Galaxy** SQLite, **shadPS4** PS4 `TROP.XML`, **RPCS3** PS3 `TROPCONF.SFM` / `TROPUSR.DAT`, and keyless **Steam Public Catalog** lists (zero login / zero Steam Guard).
  - **Optional read-only online adapters (disabled by default; secrets saved only in Windows Credential Manager or env vars):** Interactive in-app desktop sign-in for **PlayStation (PSN)**, **Steam**, and **HoYoLAB** (ZZZ, Genshin Impact, Honkai: Star Rail), plus **Xbox / PC Game Pass (OpenXBL)**, **RetroAchievements**, and Vanguard-safe **VALORANT** match stats.
  - **Offline local icon & guide cache:** Validates image magic bytes (PNG/JPEG/WebP/GIF, `<= 2 MiB`), serves all artwork locally under strict CSP (`img-src 'self'`), and caches spoiler-safe unlock guides (PowerPyx + Steam Community Guides with uploader attribution & Missable detection).

## Non-Negotiable Rules & Security

- **Never awards official platform achievements.** Every unlock records honest provenance (`source`, `verification_level`, `origin`). Manual `self_reported` unlocks always earn `0 XP` and never count toward Mastery or auto-earned Platinums.
- **No DRM bypass, no cracks, no anti-cheat evasion, no code injection, no memory reading/writing.**
- **Security & privacy by default:** Loopback-only servers (`127.0.0.1`), `Host`-header allowlist, strict CSP (`default-src 'none'`, `form-action 'none'`, zero inline `<script>`/`style=`, zero external browser requests, `textContent`-only DOM), CSRF tokens on all POST actions, plugins disabled by default, no secrets in git or SQLite.

## Quick Start

### Option A: Windows Setup Wizard (Recommended — Zero Python Install)

1. Download **`AchievementTracker-Setup.exe`** from [GitHub Releases](https://github.com/Dolphiny-1412/Achievement-tracker/releases).
2. Double-click `AchievementTracker-Setup.exe` and click **Install** (no admin prompt required; re-running it later upgrades in-place without losing any data).
3. Launch **Achievement Tracker** from your Desktop or Start Menu — the built-in **First-Run Setup Wizard** walks you through scanning your games, optionally connecting Steam/PSN/Xbox/HoYoLAB/RetroAchievements, and syncing in under a minute.

### Option B: Standalone Portable USB Bundle (Zero Install)

1. Download **`AchievementTracker-Portable-win64.zip`** from [GitHub Releases](https://github.com/Dolphiny-1412/Achievement-tracker/releases).
2. Extract anywhere — including onto a USB stick.
3. Double-click **`AchievementTracker.exe`** (or **`Launch Achievement Tracker.bat`**). Because `portable.flag` sits next to the launcher, your entire library (`tracker.db`, settings, backups, cached icons) stays inside `data\`.
4. To upgrade later, run **`Update From Older Version.bat`** inside the new portable folder to migrate your database, settings, and cached icons automatically.

### Option C: From Source (Developer Setup — Windows 10/11, Python 3.12+)

```bat
git clone https://github.com/Dolphiny-1412/Achievement-tracker.git
cd Achievement-tracker
python -m venv .venv
.venv\Scripts\activate.bat
pip install -e ".[dev]"
pytest -q
```

Start the live monitor + local dashboard:
```bat
achievement-tracker serve --with-monitor
```
Or run silently in the Windows System Tray (with automatic hot-reload on code changes):
```bat
achievement-tracker tray
```

## Common CLI Commands

```bat
rem Auto-discover games offline (Steam, Epic, Xbox, Ubisoft, Battle.net, GOG, Riot, or custom folders)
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

achievement-tracker plugin enable xbox
achievement-tracker secret set xbox_api_key
achievement-tracker import-xbox --cache-icons

achievement-tracker sync-hoyolab
achievement-tracker sync-playtime
achievement-tracker sync-guides

rem Backfill Steam catalogs, global unlock rarity %, hidden flags & descriptions, and HD game art
achievement-tracker match-steam-catalog --sync-schemas --cache-icons
achievement-tracker sync-rarity
achievement-tracker sync-metadata
achievement-tracker sync-game-icons
achievement-tracker sync-icons

rem Profile score, Windows system tray & startup toggle
achievement-tracker score
achievement-tracker tray
achievement-tracker startup enable

rem Safe online SQLite backup, restore, export & USB drive relocation
achievement-tracker backup
achievement-tracker export backup.json
achievement-tracker relocate-drive D E

rem Build Windows Setup Wizard (.exe) or Portable USB bundle (.zip)
achievement-tracker build-installer dist\AchievementTracker-Setup.exe --embed-python-zip python-embed-amd64.zip --overwrite
achievement-tracker build-portable dist\AchievementTracker-Portable-win64 --embed-python-zip python-embed-amd64.zip --zip --overwrite
```

## Integrating with Existing Launchers & Tools

- **Read-only Integration API (`/api/v1`):** `GET /api/v1/health`, `GET /api/v1/games` (filterable by `?platform=steam&external_id=...` or `?name=...`), `GET /api/v1/games/<id>/achievements`, `GET /api/v1/events?since=<iso>`, and deep-linking via `http://127.0.0.1:8765/?game=<id>`.
- **Playnite plugin:** Ready-to-drop Generic Extension under `integrations/playnite/`.
- **Heroic / Lutris / custom launcher hook:** `integrations/heroic/after_game_hook.bat`.
- Full details: [docs/architecture/03-integrations-and-distribution.md](docs/architecture/03-integrations-and-distribution.md).

## Project Layout

| Path | Purpose |
|---|---|
| `src/achievement_tracker/` | Core package (pure Python stdlib runtime on 64-bit Windows, SQLite schema v22) |
| `tests/` | Automated test suite (`349` tests via `pytest`) |
| `integrations/` | Playnite bridge & Heroic/custom launcher hooks |
| `sdk/` | Layer 2 connector client SDK & external plugin example |
| `fixtures/` | Runnable fake test game for Layer 2 connector protocol |
| `docs/` | Architecture docs, threat models, feasibility research & `STATUS.md` |

## License

MIT. See [LICENSE](LICENSE).
