# Project Status

Last updated: 2026-12-14

> **Note on provenance:** When this Windows session began, the repository
> (`origin/main`, commit `e8ba636`) contained only `README.md`, `LICENSE`, and
> `.gitignore`. No earlier Python implementation was present locally or on
> GitHub. The core codebase below was rebuilt from scratch to match the
> project specification.

## Summary

- **Current phase:** Milestone 8 (Real-Time Watchers: `shadPS4` + Live Steam `.bin` + Declarative File Watcher, `/api/v1/events`, and Progressive Spoiler-Free Hint System, schema v6) — **COMPLETE**.
- **Next milestone:** Apply owner's chosen UI direction from the 6-theme exploration prototypes (`docs/theme-prototypes/`), wire live `/api/v1/events` unlock popups and progressive hint reveal controls into the live dashboard UI, then polish & push to GitHub when approved.

## Completed

- **Core package rebuilt (`src/achievement_tracker/`):**
  - `timeutil.py`: fixed-width UTC ISO timestamps (`YYYY-MM-DDTHH:MM:SS.mmmZ`), naive-datetime rejection.
  - `db.py` + `migrations/001_initial.sql` .. `004_metadata_and_platforms.sql`: SQLite connection (`foreign_keys=ON`, `WAL`, `busy_timeout`), explicit `BEGIN IMMEDIATE` transactions, transactional migrations with `PRAGMA user_version` (currently v4), refusal of newer schemas, schema-level invariants, achievement metadata (`platform`, `grade`, local `icon_path`/`icon_locked_path`), and `game_external_ids`.
  - `events.py`: `record_event()` with `idempotency_key` deduplication (first delivery wins).
  - `rules.py` + `rulesets/default_rules.json`: Milestone 1 declarative JSON rule definitions (`first_launch`, `total_playtime_seconds`, `session_count`, `daily_streak`; `per_game` and `global` scopes), strict validation (no `eval`, no user Python), pure `evaluate_rules()`, and `compute_rule_progress()`.
  - `unlocks.py`: transactional `evaluate_database()`, `record_rule_matches()`, `record_connector_event()`, `record_manual_achievement()`, `record_imported_achievements()`, and `list_unlocks()` keeping every provenance source (`tracker_auto`, `game_connector`, `tracker_manual`, `platform_import`, `emulator`) strictly separated.
  - `credentials.py`: Milestone 5 secret resolution (env vars first, then Windows Credential Manager via `advapi32.dll` `CredReadW`/`CredWriteW`/`CredDeleteW` with zero third-party deps; never printed or stored in repo/SQLite).
  - `plugins.py` + `sdk/example_save_reader/`: plugin manifest schema validation, closed-set permissions (`network:steam`, `network:retroachievements`, `read_files`), **disabled by default** state (`<data_dir>/plugins.json`), and out-of-process subprocess runner with stripped environment for external/untrusted plugins.
  - `icons.py`: Milestone 5.5 local icon cache (`<data_dir>/cache/icons/`), HTTPS + CDN host allowlist, raster magic-byte verification (PNG/JPEG/WebP/GIF — rejects SVG/HTML), 2 MiB size cap, SHA-256 deterministic paths, resumable downloads, served locally at `GET /api/icons/<platform>/<file>`.
  - `adapters/steam.py`, `adapters/retroachievements.py`, `adapters/psn.py`: strictly read-only Layer 3 adapters behind disabled-by-default manifests — Steam (`GetSchemaForGame` schema-only + `GetPlayerAchievements` with icons), RetroAchievements (with badge icons), and PlayStation Network (unofficial `NPSSO` Trophy v1 OAuth + zero-auth offline `--from-json` import; unifies cross-progression games like ZZZ with PC tracking and creates console-only games cleanly).
  - `verification.py`: Milestone 2 pure verification/validation layer (operation (c)) — size cap (16 KiB), UTF-8/JSON checks, protocol v1 schema, constant-time token verification (`hmac.compare_digest`), unknown-field rejection, token dropped before recording.
  - `connector.py`: loopback-only TCP NDJSON server (`127.0.0.1`, per-session 256-bit random token, 5s socket timeout, 16-connection ceiling, `allow_reuse_address=False`).
  - `sdk/python_connector_client.py` + `fixtures/test_game.py`: zero-dependency protocol v1 client and runnable fake test game (`--auto` or interactive).
  - `processes.py`: `ProcessInfo`, `ProcessProvider` protocol, `FakeProcessProvider`, `PsutilProcessProvider` (read-only process list).
  - `registry.py`: games, aliases, `rename_game()`, `relocate_drive()`, executable rules (`process_name`, `exe_path`, `install_dir`, `excluded`, plus `{DRIVE}:\...` drive-independent matching for removable drives), case/slash-insensitive `Matcher` with strict directory boundary matching.
  - `discovery.py`: Milestone 1.5 offline read-only scanner for Steam (`libraryfolders.vdf` / `appmanifest_*.acf`), Epic (`.item`), GOG (`goggame-*.info`), custom folders, 5-tier offline title waterfall (manifest → catalog → filtered Windows PE version strings → top folder → `.exe` stem), live unregistered running-game suggestions, and idempotent registration.
  - `backup.py`: Milestone 3 safe online SQLite backup (`sqlite3.Connection.backup()` + `PRAGMA integrity_check` + atomic replace), verified restore (with automatic pre-restore safety backup and auto-migration of older schemas), and versioned JSON export (`export_version: 1`).
  - `sessions.py`: `SessionTracker.recover()` / `poll()`, `(pid, create_time)` process identity, heartbeat (`last_seen_at`), `end_grace_seconds` (default 10s), `pending` for ambiguous multi-game matches, no-op on provider failure, `playtime_seconds()`.
  - `paths.py` + `cli.py`: portable mode (`portable.flag` next to app switches only base data dir to `<app>/data/`), `add-game`, `add-rule`, `rename-game`, `relocate-drive`, `list-games`, `scan`, `processes`, `monitor`, `sessions`, `evaluate`, `achievements`, `status`, `backup`, `restore`, `export`, `plugin`, `secret`, `import-steam`, `import-ra`, `connector`, `serve [--with-monitor] [--with-connector] [--port] [--no-browser]`.
  - `server.py` + `ui/`: Milestone 4 local browser-tab dashboard — loopback bind, `Host`-header allowlist, strict CSP (`form-action 'none'`, no external calls, `textContent`-only DOM), read-only GET APIs (`/api/summary`, `/api/sessions`, `/api/achievements`, `/api/csrf`), smooth 1s client-side active session ticker, achievement views with provenance badges & Layer 1 progress bars, and CSRF-authenticated `POST /api/actions/*` (add/rename game, record manual achievement, evaluate rules, create live online backup).
- **Documentation:** `docs/architecture/01-stack-and-architecture.md`, `docs/architecture/02-connector-protocol.md`, `docs/research/01-feasibility-matrix.md`, `docs/research/02-layer3-adapters-and-packaging.md`.

## Step 0: Windows Verification Results

Environment: Windows (win32), Python 3.13.5 (`C:\Users\youss\AppData\Local\Programs\Python\Python313\python.exe`), SQLite 3.49.1, `psutil` 7.2.2, `pytest` 9.2.0.

| Check | Status | Details |
|---|---|---|
| 1. `.venv` + `pip install -e ".[dev]"` + `pytest` | **VERIFIED** | `86 passed in 5.88s` (full suite) and `4 passed in 1.64s` (`tests/test_psutil_provider.py` outside sandbox). Caught and fixed a genuine Windows venv quirk in `test_psutil_provider.py`: on Windows, `.venv\Scripts\python.exe` is a redirector stub that spawns `sys._base_executable`, so `psutil` reports the base interpreter path rather than `sys.executable`. |
| 2a. `serve --with-monitor` end-to-end with stand-in process (`cmd.exe`) | **VERIFIED** | Registered `cmd.exe`, ran `achievement-tracker serve --with-monitor --no-browser --port 8799 --interval 1 --grace 4`. Confirmed `/` → 200, `playing_now: true` while running (`playtime_seconds: 3.069`), still open 2s after exit (inside 4s grace), closed as `process_exit` after grace with `ended_at` equal to `last_seen_at` (`17:48:42.371Z`), `POST` → 405, foreign `Host` → 403. |
| 2b. `serve --with-monitor` with a real game (Zenless Zone Zero) | **VERIFIED** | Registered `ZenlessZoneZero.exe` and ran `achievement-tracker serve --with-monitor` in a normal `cmd` shell. Verified full lifecycle in browser (`http://127.0.0.1:8765/`): live session start (`18:34:18Z` / `8:34:18 PM` local), session adoption across a `serve` restart (`recover()` adopted the running session instead of splitting it), "Playing now" indicator while playing, and clean shutdown after closing ZZZ ("Playing now" cleared to `Nothing detected`, session recorded as `process_exit` ending at `8:43:42 PM`, total playtime stayed accurately at `9m 24s`, 14-day bar updated for today). |
| 3. `psutil` `exe_path` visibility on Windows (real game + protected processes) | **VERIFIED** | In normal Windows execution (`380` total processes while ZZZ + HoYoPlay + Vanguard `vgtray.exe` were running): `psutil` returned full `exe_path` for `ZenlessZoneZero.exe` (`F:\HoYoPlay\games\ZenlessZoneZero Game\ZenlessZoneZero.exe`), `HYP.exe`, `HYPHelper.exe`, `vgtray.exe`, `svchost.exe`, `lsass.exe`, `explorer.exe`. Only `2`–`3` kernel/system processes (such as `System`, PID 4) had hidden `exe_path`, and `Registry` returned a non-drive name. Active Vanguard/VALORANT game process remains **NOT RUN** (test last). |
| 4. Zenless Zone Zero vs HoYoPlay launcher process separation | **VERIFIED** | Completely distinct. HoYoPlay runs `HYP.exe` + `HYPHelper.exe` (`D:\New folder\HoYoPlay\1.20.1.392\`). ZZZ runs `ZenlessZoneZero.exe` (`F:\HoYoPlay\games\ZenlessZoneZero Game\ZenlessZoneZero.exe`) alongside `UnityCrashHandler64.exe` and `ZFGameBrowser.exe`. Matching on `process_name="ZenlessZoneZero.exe"` does **not** match HoYoPlay or helper processes, so **no exclusion rule is needed** for process-name matching. (Note: if folder-based matching is added later, `UnityCrashHandler64.exe` and `ZFGameBrowser.exe` should be excluded.) |

## Known Limitations & Open Questions

- Dashboard 14-day activity strip splits days in browser local time while SQLite stores UTC.
- **RESOLVED (anti-cheat handle audit — VERIFIED):** Inspected `psutil` 7.2.2's Windows implementation (`_pswindows.py`): `Process.create_time()` and `Process.exe()` call `OpenProcess` first before falling back. Replaced the default Windows provider with `WindowsSnapshotProcessProvider` (`NtQuerySystemInformation(SystemProcessInformation=5)` + `SystemProcessIdInformation=88` + `QueryDosDeviceW` — **zero `OpenProcess` calls across the entire OS**), plus a built-in anti-cheat process blocklist (`VALORANT`, Vanguard `vgtray.exe`/`vgc.exe`, `Fortnite`, Easy Anti-Cheat, BattlEye, etc.) that skips even per-PID path queries (`exe_path=None`, strictly `process_name`-only detection). Active VALORANT game session test remains **NOT RUN** (test last).
- Typing bare `python` on this machine hits the Microsoft Store app-execution alias stub; use `.venv\Scripts\python.exe` (or `.venv\Scripts\achievement-tracker.exe`) instead.

## Milestone 1: Rules Engine (Layer 1) Results

| Check | Status | Details |
|---|---|---|
| Full automated test suite (`pytest`) | **VERIFIED** | `121 passed in 8.78s` (86 existing + 35 new tests in `tests/test_rules.py` covering JSON validation errors, pure evaluation for all 4 condition types, exact threshold crossing timestamps, UTC midnight streaks, idempotency, non-collision with `platform_import`, thresholds crossed during interrupted/adopted recovered sessions, and CLI integration). |
| Running `achievement-tracker evaluate` / `achievements` against owner's live DB (`%LOCALAPPDATA%\AchievementTracker\tracker.db`) | **VERIFIED** | Ran in `cmd` with `.venv` active: first `evaluate` unlocked `[Zenless Zone Zero] First Launch (first_launch)` and `[Global] Press Start (global_first_session)` at `2026-12-12T18:34:18.436Z` (`source=tracker_auto`, `verification=rule_derived`, `origin=rules_engine`). Second `evaluate` printed `no new achievements unlocked` (live idempotency verified). |

## Milestone 1.5: Offline Game Auto-Discovery & `install_dir` Matching Results

| Check | Status | Details |
|---|---|---|
| Full automated test suite (`pytest`) | **VERIFIED** | `136 passed in 6.72s` (121 existing + 15 new tests covering schema v2→v3 live upgrade preservation, strict `install_dir` boundary matching + helper exclusions, `rename_game()`, Steam/Epic/GOG/folder scanners, PE placeholder filtering, title waterfall, `--running` suggestions, and CLI `scan` / `rename-game`). |
| Real-machine dry-run (`achievement-tracker scan --steam` / `--epic` / `--folder "D:\New folder\Games"` / `--running`) | **VERIFIED** | `scan --steam` found `62` games (`7` skipped); `scan --folder "D:\New folder\Games"` found `133 / 133`; `scan --epic` upgraded for Epic Games Launcher v2 (`com.epicgames.eglv2/installations.jsonl` + `catalog-cache.json`) and detected **Fortnite** (`D:\New folder\Epic Games\Fortnite`); `scan --running` live-detected **Phantom Blade Zero** (`PBZ.exe`). |

## Milestone 2: Connector Protocol & Test Game Results

| Check | Status | Details |
|---|---|---|
| Threat-model review (`docs/architecture/02-connector-protocol.md`) | **VERIFIED** | Documented spoofed local events, local port abuse (DoS / browser cross-origin / port hijacking), and token leakage mitigations. |
| Full automated test suite (`pytest`) | **VERIFIED** | `157 passed in 10.38s` (136 existing + 21 new tests in `tests/test_connector.py` covering verification rules, constant-time auth rejection, browser HTTP probe rejection, oversized line rejection, unknown-game rejection, idempotency, provenance separation, zero token leakage into SQLite, and live subprocess execution of `fixtures/test_game.py --auto` against `ConnectorServer`). |
| Real Lethal Company BepInEx mod over protocol v1 | **NOT RUN** | Deferred until after core milestones or when owner wants to build the C# BepInEx demo mod. |

## Milestone 3: Backup, Restore & Portable Mode Results

| Check | Status | Details |
|---|---|---|
| Full automated test suite (`pytest`) | **VERIFIED** | `167 passed in 11.21s` (157 existing + 10 new tests in `tests/test_backup_portable.py` covering `portable.flag` base-dir switching, live online SQLite backup while WAL connection is open, verified restore with pre-restore safety backup, corrupt/empty/newer-schema rejection, v2→v3 auto-migration on restore, versioned JSON export, `{DRIVE}:\` matching + `relocate-drive`, and CLI end-to-end). |
| Physical USB stick / two-PC portable drive test | **NOT RUN** | Requires copying the app + `portable.flag` onto an actual USB drive and running on a second machine or remounted drive letter. |

## Milestone 4: Dashboard UI Improvements Results

| Check | Status | Details |
|---|---|---|
| Full automated test suite (`pytest`) | **VERIFIED** | `170 passed in 11.26s` (167 existing + 3 comprehensive new test suites in `tests/test_server.py` covering `/api/achievements` + progress fractions, CSRF token + `Origin`/`Sec-Fetch-Site`/`Content-Type`/body-size rejection, and authenticated `add-game`, `rename-game`, `manual-achievement`, `evaluate`, and `backup` actions; all CSP, no-external-URL, and no-`innerHTML` tests remain green). |
| Visual inspection & interactive click-through in owner's browser (`achievement-tracker serve --with-monitor`) | **PARTIALLY VERIFIED** | Upgraded Overview UI verified in owner's browser (`Mode: installed`, `Idle`, Overview/Achievements/Manage tabs, `Achievements: 2`, `Synced ... (local-only, CSRF enabled)`). Added one-click **Detect Running Games** + **Track Game** panel (`/api/running-suggestions`) with multi-process deduplication; live click-through of Achievements/Manage/Track Game awaits owner test. |

## Milestone 5: Optional Layer 3 Adapters & Plugin Isolation Results

| Check | Status | Details |
|---|---|---|
| Research doc (`docs/research/02-layer3-adapters-and-packaging.md`) | **VERIFIED** | Documented Steam key/privacy rules, RetroAchievements API, PlayStation PC / other emulators, Windows Credential Manager/DPAPI, plugin isolation, portable packaging, and existing open-source trackers with confidence labels. |
| Full automated test suite (`pytest`) | **VERIFIED** | `186 passed in 21.61s` (170 existing + 16 new tests in `tests/test_adapters.py` covering manifest validation, disabled-by-default enforcement, HTTPS/host allowlist refusal, Steam read-only import & privacy-error handling, RetroAchievements import & emulator provenance, non-mixing of `platform_import`/`emulator` with `tracker_auto`, out-of-process execution of `sdk/example_save_reader`, stripped-env secret isolation spy test, credential lookup priority, and CLI `plugin` commands). |
| Live Steam import (Phantom Blade Zero with owner's Steam key + auto-detected SteamID64) | **VERIFIED** | Ran live on Windows: `achievement-tracker import-steam --game "Phantom Blade Zero" --cache-icons` auto-detected SteamID64 from `loginusers.vdf`, matched linked AppID, and imported `66 achievements seen, 5 newly unlocked, 0 already unlocked`. Expanded CDN allowlist in `icons.py` (`*.steamstatic.com`, `*.playstation.com`, `*.playstation.net`) so icon caching covers all official Steam & PlayStation CDN subdomains. |
| Live RetroAchievements import | **NOT RUN** | Requires owner's optional RetroAchievements username + Web API key and `achievement-tracker plugin enable retroachievements`. |
| Live Windows Credential Manager write/read (`achievement-tracker secret set/status`) | **VERIFIED** | Ran live on Windows in `cmd`: `secret set psn_npsso` and `secret set steam_api_key` both saved cleanly via Win32 `CredWriteW` and read back via `CredReadW`. |

## Milestone 5.5: Real Achievement Catalogs, Local Icon Cache & PSN Adapter Results

| Check | Status | Details |
|---|---|---|
| Full automated test suite (`pytest`) | **VERIFIED** | `197 passed` (including tests for Epic v1 `.item` + Epic v2 `com.epicgames.eglv2/installations.jsonl`, CDN host/SVG/size rejection, resumable icon caching, Steam legacy CDN rewrite & HTML-200 fallthrough, SQL `game_id`/`platform` icon-cache filtering, `import-steam --all` per-game HTTP 403 fallback to schema-only catalog, Steam schema-only sync + local `/api/icons/...` serving & traversal rejection, PSN disabled-by-default & expired NPSSO errors, cross-progression unification of Zenless Zone Zero + console-only Astro Bot with Bronze/Gold/Platinum grades, and offline PSN JSON import + `--console` / `link-game` CLI). |
| Live Steam CDN icon URL resolution & caching (`sync-icons --game "Phantom Blade Zero"`) | **VERIFIED** | Confirmed Valve's `GetSchemaForGame/v2` legacy `steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/...` URLs return HTTP 404 (and `community.fastly.steamstatic.com` returns HTML 200, safely rejected by magic-byte check), while `shared.fastly.steamstatic.com/community_assets/images/apps/4115450/...jpg` returns real `image/jpeg` (`ffd8ffe0`). Owner ran `sync-icons --game "Phantom Blade Zero"` and confirmed all icons cached and rendered. |
| Live full-account PSN trophy sync (`import-psn --cache-icons`) | **VERIFIED** | Ran live on Windows across owner's entire PSN account: **142 games** (`14` automatically unified onto existing PC games, `128` new console-only), **6,555 trophies seen**, **1,079 total unlocked** (`983` newly unlocked + `96` from prior ZZZ sync), and **6,405+ official PNG icons** cached locally (`31` high-res 512×512 PS5 PNGs like *Assassin's Creed Valhalla* at ~530 KiB exceeded the initial 512 KiB cap; raised `MAX_ICON_BYTES` to 2 MiB). |
| Live full-library Steam sync & icon cache (`import-steam --all --cache-icons`) | **VERIFIED** | Ran live on Windows across all 62 installed Steam games: **46 synced**, **3 private/unowned (catalog only)**, **13 without Steam achievements**; **1,920 definitions**, **187 total unlocked** (`182` new + `5` prior), and **3,703 icons cached** (`2,854` downloaded + `849` already cached; `5` remote Steam CDN HTTP 403s). |

## Milestone 6: Zero-Handle Windows Process Provider & Large-Library Dashboard Upgrade Results

| Check | Status | Details |
|---|---|---|
| `psutil` Windows handle audit | **VERIFIED** | Confirmed `psutil` 7.2.2 calls `OpenProcess` first in `create_time()` and `exe()`. Built `WindowsSnapshotProcessProvider` (`NtQuerySystemInformation` only — zero `OpenProcess` calls anywhere) + built-in anti-cheat blocklist skipping per-PID path queries (`exe_path=None`). |
| Live Windows snapshot verification (`achievement-tracker processes`) | **VERIFIED** | Ran live on Windows (`388` processes): `vgtray.exe` returned `<exe path hidden>` (blocklist enforced, zero per-PID query), while `steam.exe` and `PBZ.exe` returned full DOS paths with zero `OpenProcess` calls. |
| Large-library dashboard upgrade (`/api/summary` + `/api/achievements` + UI) | **VERIFIED** | Eliminated N+1 session queries in `/api/summary`, added per-game completion bars (`unlocked / total`), platform badges, Platinum/Gold/Silver/Bronze trophy breakdown, server-side search + platform filter + pagination (`limit`/`offset`) on `/api/achievements`, clickable game rows, and lightweight polling (no background `/api/achievements` re-fetch). Owner verified live in browser across 320 games & 1,270 unlocks. |
| Portable Windows USB packager (`portable.py`, `__main__.py`, `achievement-tracker build-portable`) | **VERIFIED** | Pure-stdlib 64-bit Windows runtime (`Launch Achievement Tracker.bat`, `achievement-tracker.bat`, `portable.flag`, optional official embeddable Python ZIP extraction with Zip Slip protection + `python*._pth` config, optional online SQLite backup + safe icon copy, never copies secrets/credentials). Subprocess isolation verified in `tests/test_portable_bundle.py`; physical USB drive test on second PC remains **NOT RUN**. |
| Full automated test suite (`pytest`) | **VERIFIED** | `206 passed` (202 existing + 4 portable USB bundle tests in `tests/test_portable_bundle.py`). |

## Milestone 7: Launcher Integration Surface (`/api/v1`, Playnite/Heroic Bridges) & Standalone Release Packaging

| Check | Status | Details |
|---|---|---|
| Read-only Integration API v1 (`/api/v1/health`, `/api/v1/games`, `/api/v1/games/<id>/achievements`, `/?game=<id>`) | **VERIFIED** | Loopback-only, Host-allowlisted, GET-only API returning external IDs, completion %, playtime, provenance, and connector port (never tokens). `serve --with-connector` writes and cleans up `<data_dir>/runtime-connector.json` for local mod/launcher discovery. |
| Playnite & Heroic integration templates (`integrations/playnite/`, `integrations/heroic/`, `docs/architecture/03-integrations-and-distribution.md`) | **VERIFIED** (files & static checks); live Playnite plugin load **NOT RUN** | Playnite PowerShell Generic Extension looks up games by Steam AppID or title via `/api/v1/games` and opens `/?game=<id>` or displays completion summary; Heroic post-game hook triggers `achievement-tracker evaluate`. |
| Standalone downloadable Windows ZIP (`build-portable --zip --embed-python-sha256` + `.github/workflows/release-portable.yml`) | **VERIFIED** (live embedded runtime smoke test on Windows); GitHub Actions tag run **NOT RUN** | Built real `10.52 MB` `dist\AchievementTracker-Portable-win64.zip` with official `python-3.13.5-embed-amd64.zip` (pinned SHA-256 `7d2650fd9d1b9d002d4a315d5f354247fd6a44f30517c7ef577b08f57a0fb6d9`). Live smoke test with cleared `PYTHONPATH`/`PYTHONHOME`/`ACHIEVEMENT_TRACKER_*` verified `runtime\python.exe -m achievement_tracker status` (`mode: portable`), `processes` (zero `psutil`, zero `OpenProcess`), and `serve --with-monitor --with-connector` (`/` → 200, `/api/v1/health` → 200, `runtime-connector.json` created). |
| Keyless offline local Steam `.bin` reader (`steam_local.py`, `achievement-tracker import-steam-local`) | **VERIFIED** | Pure-Python Valve binary VDF parser reading `<Steam>\appcache\stats\UserGameStatsSchema_<appid>.bin` + `UserGameStats_<acct>_<appid>.bin` with zero API key, zero network, and Private-profile support. Verified live on owner's Steam cache (*ELDEN RING NIGHTREIGN* `37/37`, *Phantom Blade Zero* `8/66`, *Red Dead Redemption 2* `51` catalog defs, *Hollow Knight* `63` defs with blank gray icons cleaned). |
| Manage tab one-click Scan, Offline Steam Sync, Icon Cache & Plugins UI (`server.py`, `ui/`) | **VERIFIED** (automated); live browser click-through **NOT RUN** | Added CSRF-protected `POST /api/actions/scan-library`, `import-steam-local`, `sync-icons`, `toggle-plugin`, and read-only `GET /api/plugins-status` (never exposes secret values), plus `README.md` updated for standalone & developer setup. |
| Backend polish: Steam exit auto-sync, blank icon URL cleanup, `merge-games` & `find-duplicates` | **VERIFIED** | Monitor now automatically reads local Steam `appcache\stats\*.bin` offline when a Steam game session ends; trailing-slash blank Steam icon URLs (e.g. Hollow Knight missing gray icons) are skipped & cleaned without failing; atomic `merge_games()` + `find-duplicates` + trademark-insensitive `find_game_loose()` unify duplicate cross-platform entries while preserving earliest unlock timestamps and all sessions/rules. |
| Offline Xbox / PC Game Pass discovery (`scan --xbox` reading `MicrosoftGame.config`) | **VERIFIED** (automated tests); live XboxGames drive scan **NOT RUN** | Added `scan_xbox()` parsing `ShellVisuals/@DefaultDisplayName`, `TitleId` (linked as `xbox` external ID), and launch `.exe` with XML entity guard. |
| Local game icons (`005_game_icons.sql`, `game_icons.py`, `sync-game-icons`, dashboard Games & Playing Now) | **VERIFIED** (automated tests); live `sync-game-icons` on owner's 320 games **NOT RUN** yet | Schema v5 adds `games.icon_url`/`icon_path`. Pure-stdlib icon pipeline: (1) PSN title icon URL, (2) read-only Windows PE `RT_GROUP_ICON`/`RT_ICON` extractor (`LOAD_LIBRARY_AS_DATAFILE`) with pure-Python 24/32-bit DIB→PNG encoder, (3) local Steam `appcache/librarycache` or CDN header, (4) cached Platinum/trophy fallback for console-only games. Served locally at `/api/icons/...` under strict CSP. |
| Sleek Gaming Hub UI overhaul (Steam/Playnite two-pane sidebar, Game Detail Hero, Achievements sort, Merge Games UI) | **VERIFIED** (automated CSP/no-`innerHTML`/no-external-URL + API tests); live browser check **NOT RUN** yet | Redesigned dashboard with dark obsidian aesthetic, searchable/filterable/sortable left Library sidebar (`/` shortcut), rich Game Detail Hero banner (80×80 icon, completion bar, playtime, per-game Plat/Gold/Silver/Bronze counts), Recent Unlocks shelf, Now Playing hero banner, Achievements sort (`default`/`grade`/`title`/`locked`), fallback source icon badges, live unlock toast, Xbox scan checkbox, and Merge Games form. |
| Full automated test suite (`pytest`) | **VERIFIED** | `223 passed` (including CSP, zero-`innerHTML`, zero-external-URL, achievements sort, per-game trophy grades, recent unlocks, and game icon tests). |

## Milestone 8: Real-Time Watchers (`shadPS4`, Live Steam `.bin`, Declarative Files) & Progressive Spoiler-Free Hints

| Check | Status | Details |
|---|---|---|
| Schema migration `006_hints_and_hidden.sql` (v5 → v6) | **VERIFIED** | Adds `is_hidden`, `missable`, `hint_tags` to `achievements` and creates `achievement_hints` (`tier IN (1, 2, 3)`). Captures `is_hidden` from Steam Web API, local Steam `.bin`, PSN (`trophyHidden`), and `shadPS4` (`hidden="yes"`). |
| `shadPS4` PS4 emulator trophy reader & local icon importer (`shadps4.py`, `import-shadps4`, `POST /api/actions/import-shadps4`) | **VERIFIED** (automated tests); live Bloodborne/`shadPS4` run **NOT RUN** | Strictly read-only parser for `TROP.XML` (4 MiB cap, rejects `<!DOCTYPE`/`<!ENTITY` XXE/XML bombs), maps Platinum/Gold/Silver/Bronze + `is_hidden` + timestamps, validates raster magic bytes & copies local `TROP*.PNG` and `ICON0.PNG` into `<data_dir>/cache/icons/` using safe `<bucket>/<24-hex>.<ext>` paths, and records unlocks with `source='emulator'`, `origin='emulator'`, `verification_level='connector_reported'`. |
| Declarative read-only file watchers & `LiveWatcherManager` (`watchers.py`, `watch-file` CLI, wired into `cli.run_monitor`) | **VERIFIED** | General-purpose, zero-`eval` declarative rules (`json` dot-paths, `ini` section/option, `text_log` contains/bounded-regex) plus bulk user-pointed `json_map` and `ini_map` achievement state readers with automatic catalog enrichment (matches existing game titles/descriptions/grades/icons; zero crack-group names or paths; 2 MiB size cap; stored in `<data_dir>/watchers.json`, honestly labeled `game_connector`). Stat-fingerprinted `LiveWatcherManager` monitors active Steam `.bin` files mid-session, `shadPS4` `TROP.XML`, `RPCS3` `TROPUSR.DAT`, and declarative files on every poll cycle. |
| `RPCS3` PS3 emulator trophy reader & watcher (`rpcs3.py`, `import-rpcs3`, `POST /api/actions/import-rpcs3`) | **VERIFIED** (automated binary/XML/icon tests); live RPCS3 run **NOT RUN** | Strictly read-only parser for `TROPCONF.SFM` (XXE-guarded) + big-endian PS3 `TROPUSR.DAT` (magic `0x818F54AD`, Table Type 6 unlock flags + PS3 Gregorian microsecond timestamps) + local `TROP*.PNG` & `ICON0.PNG` icon caching under `source='emulator'`. |
| Live unlock event feed (`GET /api/v1/events?since=<iso>&limit=<n>`) | **VERIFIED** | Loopback-only, Host-allowlisted read-only feed returning chronological unlock events recorded after `since` plus `cursor` for live dashboard toasts and launcher integrations. |
| Progressive 3-tier spoiler-free hint system (`hints.py`, `GET /api/achievements/<id>/hints?max_tier=0..3`, CSRF-protected `POST /api/actions/set-hint` & `/api/actions/import-hints`, CLI `hints show/set/import/export`) | **VERIFIED** | Tier 1 (zero-spoiler nudge) → Tier 2 (specific direction) → Tier 3 (exact requirement). Verified strict non-leakage: requesting `max_tier=1` never transmits Tier 2/3 text while reporting `available_tiers`. Includes built-in automatic live-progress hints for `tracker_auto` rules and portable JSON hint pack import/export (`schema_version: 1`). |
| Full automated test suite (`pytest`) | **VERIFIED** | `235 passed in 16.95s` (223 prior + 12 new tests in `tests/test_shadps4_and_watchers.py` and `tests/test_hints.py`). |

## Next Actions

1. Review feedback on the 6 UI theme prototypes (`docs/theme-prototypes/`), then bring the chosen visual direction + live `/api/v1/events` toast popups + progressive spoiler-free hint reveal drawer into `src/achievement_tracker/ui/`.
2. Optional live verification: run `achievement-tracker import-shadps4 --dir "<shadPS4_path>" --watch` against a real `shadPS4` install (e.g., Bloodborne), test a live mid-session Steam `.bin` unlock, and verify physical USB stick portable mode on Windows 10.
3. Review `git log` / `README.md` and push local `main` to GitHub (`origin/main`) only when owner gives the go-ahead.
