# Project Status

Last updated: 2026-12-12

> **Note on provenance:** When this Windows session began, the repository
> (`origin/main`, commit `e8ba636`) contained only `README.md`, `LICENSE`, and
> `.gitignore`. No earlier Python implementation was present locally or on
> GitHub. The core codebase below was rebuilt from scratch to match the
> project specification.

## Summary

- **Current phase:** Milestone 1.5 (Offline Game Auto-Discovery & `install_dir` matching) — **COMPLETE (136 tests passing)**.
- **Next milestone:** Milestone 2 — Connector protocol and test game (Layer 2 foundation).

## Completed

- **Core package rebuilt (`src/achievement_tracker/`):**
  - `timeutil.py`: fixed-width UTC ISO timestamps (`YYYY-MM-DDTHH:MM:SS.mmmZ`), naive-datetime rejection.
  - `db.py` + `migrations/001_initial.sql`, `002_session_heartbeat.sql`, `003_install_dir.sql`: SQLite connection (`foreign_keys=ON`, `WAL`, `busy_timeout`), explicit `BEGIN IMMEDIATE` transactions, transactional migrations with `PRAGMA user_version` (currently v3), refusal of newer schemas, schema-level invariants (one active session per game, `ended_at >= started_at`, one unlock per achievement, constrained provenance columns).
  - `events.py`: `record_event()` with `idempotency_key` deduplication (first delivery wins).
  - `rules.py` + `rulesets/default_rules.json`: Milestone 1 declarative JSON rule definitions (`first_launch`, `total_playtime_seconds`, `session_count`, `daily_streak`; `per_game` and `global` scopes), strict validation (no `eval`, no user Python), and pure `evaluate_rules()`.
  - `unlocks.py`: transactional `evaluate_database()`, `record_rule_matches()`, and `list_unlocks()` recording `source='tracker_auto'`, `verification_level='rule_derived'`, `origin='rules_engine'` with primary-key and idempotency-key deduplication.
  - `processes.py`: `ProcessInfo`, `ProcessProvider` protocol, `FakeProcessProvider`, `PsutilProcessProvider` (read-only process list).
  - `registry.py`: games, aliases, `rename_game()`, executable rules (`process_name`, `exe_path`, `install_dir`, `excluded`), case/slash-insensitive `Matcher` with strict directory boundary matching (exclusion wins; returns all candidate game IDs).
  - `discovery.py`: Milestone 1.5 offline read-only scanner for Steam (`libraryfolders.vdf` / `appmanifest_*.acf`), Epic (`.item`), GOG (`goggame-*.info`), custom folders, 5-tier offline title waterfall (manifest → catalog → filtered Windows PE version strings → top folder → `.exe` stem), live unregistered running-game suggestions, and idempotent registration.
  - `sessions.py`: `SessionTracker.recover()` / `poll()`, `(pid, create_time)` process identity, heartbeat (`last_seen_at`), `end_grace_seconds` (default 10s), `pending` for ambiguous multi-game matches, no-op on provider failure, `playtime_seconds()`.
  - `paths.py` + `cli.py`: `add-game`, `add-rule`, `rename-game`, `list-games`, `scan`, `processes`, `monitor`, `sessions`, `evaluate`, `achievements`, `serve [--with-monitor] [--port] [--no-browser]`.
  - `server.py` + `ui/`: read-only loopback dashboard (GET-only, `Host`-header allowlist, strict CSP, `PRAGMA query_only`, no external assets, `textContent`-only DOM rendering).
- **Documentation:** `docs/architecture/01-stack-and-architecture.md`, `docs/research/01-feasibility-matrix.md`.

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
- **UNVERIFIED (anti-cheat check):** Confirm from `psutil`'s Windows C implementation whether `create_time` opens a `PROCESS_QUERY_LIMITED_INFORMATION` handle, and if so whether a snapshot-only provider is required before testing VALORANT.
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
| Real-machine dry-run (`achievement-tracker scan --steam` / `scan --folder "D:\New folder\Games"`) | **NOT RUN** | Prototype v2 was verified on the owner's real drives (~69 Steam + 132/133 standalone accuracy); running the production `achievement-tracker scan` command itself on the owner's machine (and upgrading the live DB v2→v3) is ready for the owner to verify. |

## Next Actions

1. Owner tests `achievement-tracker scan --steam` and `achievement-tracker scan --folder "D:\New folder\Games"` (read-only preview first; add `--add --by-folder` only if desired).
2. Begin **Milestone 2: Connector protocol and test game** (threat model in `docs/architecture/` first, loopback TCP + per-session random token, separate verification layer, tiny fake test game script).
