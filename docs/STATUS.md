# Project Status

Last updated: 2026-12-12

> **Note on provenance:** When this Windows session began, the repository
> (`origin/main`, commit `e8ba636`) contained only `README.md`, `LICENSE`, and
> `.gitignore`. No earlier Python implementation was present locally or on
> GitHub. The core codebase below was rebuilt from scratch to match the
> project specification.

## Summary

- **Current phase:** Step 0 — Windows verification (automated checks complete; real-game checks remaining).
- **Next milestone (blocked on real-game Step 0 check):** Milestone 1 — Rules engine (Layer 1).

## Completed

- **Core package rebuilt (`src/achievement_tracker/`):**
  - `timeutil.py`: fixed-width UTC ISO timestamps (`YYYY-MM-DDTHH:MM:SS.mmmZ`), naive-datetime rejection.
  - `db.py` + `migrations/001_initial.sql`, `002_session_heartbeat.sql`: SQLite connection (`foreign_keys=ON`, `WAL`, `busy_timeout`), explicit `BEGIN IMMEDIATE` transactions, transactional migrations with `PRAGMA user_version`, refusal of newer schemas, schema-level invariants (one active session per game, `ended_at >= started_at`, one unlock per achievement, constrained provenance columns).
  - `events.py`: `record_event()` with `idempotency_key` deduplication (first delivery wins).
  - `processes.py`: `ProcessInfo`, `ProcessProvider` protocol, `FakeProcessProvider`, `PsutilProcessProvider` (read-only process list).
  - `registry.py`: games, aliases, executable rules (`process_name`, `exe_path`, `excluded`), case/slash-insensitive `Matcher` (exclusion wins; returns all candidate game IDs).
  - `sessions.py`: `SessionTracker.recover()` / `poll()`, `(pid, create_time)` process identity, heartbeat (`last_seen_at`), `end_grace_seconds` (default 10s), `pending` for ambiguous multi-game matches, no-op on provider failure, `playtime_seconds()`.
  - `paths.py` + `cli.py`: `add-game`, `add-rule`, `list-games`, `processes`, `monitor`, `sessions`, `serve [--with-monitor] [--port] [--no-browser]`.
  - `server.py` + `ui/`: read-only loopback dashboard (GET-only, `Host`-header allowlist, strict CSP, `PRAGMA query_only`, no external assets, `textContent`-only DOM rendering).
- **Documentation:** `docs/architecture/01-stack-and-architecture.md`, `docs/research/01-feasibility-matrix.md`.

## Step 0: Windows Verification Results

Environment: Windows (win32), Python 3.13.5 (`C:\Users\youss\AppData\Local\Programs\Python\Python313\python.exe`), SQLite 3.49.1, `psutil` 7.2.2, `pytest` 9.2.0.

| Check | Status | Details |
|---|---|---|
| 1. `.venv` + `pip install -e ".[dev]"` + `pytest` | **VERIFIED** | `86 passed in 5.88s` (full suite) and `4 passed in 1.64s` (`tests/test_psutil_provider.py` outside sandbox). Caught and fixed a genuine Windows venv quirk in `test_psutil_provider.py`: on Windows, `.venv\Scripts\python.exe` is a redirector stub that spawns `sys._base_executable`, so `psutil` reports the base interpreter path rather than `sys.executable`. |
| 2a. `serve --with-monitor` end-to-end with stand-in process (`cmd.exe`) | **VERIFIED** | Registered `cmd.exe`, ran `achievement-tracker serve --with-monitor --no-browser --port 8799 --interval 1 --grace 4`. Confirmed `/` → 200, `playing_now: true` while running (`playtime_seconds: 3.069`), still open 2s after exit (inside 4s grace), closed as `process_exit` after grace with `ended_at` equal to `last_seen_at` (`17:48:42.371Z`), `POST` → 405, foreign `Host` → 403. |
| 2b. `serve --with-monitor` with a real game (Zenless Zone Zero) | **PARTIALLY VERIFIED** | Registered `ZenlessZoneZero.exe` and ran `achievement-tracker serve --with-monitor` in a normal `cmd` shell. Confirmed live detection (`started session 1: Zenless Zone Zero`) and 38s of heartbeats (`18:34:18.436Z -> 18:34:56.810Z`). Server was stopped via `Ctrl+C` before the 10s post-exit grace window completed, so session 1 remained open (`PLAYING`); clean `process_exit` end + browser "Playing now" clear on a real game is still **NOT RUN**. |
| 3. `psutil` `exe_path` visibility on Windows (real game + protected processes) | **VERIFIED** | In normal Windows execution (`380` total processes while ZZZ + HoYoPlay + Vanguard `vgtray.exe` were running): `psutil` returned full `exe_path` for `ZenlessZoneZero.exe` (`F:\HoYoPlay\games\ZenlessZoneZero Game\ZenlessZoneZero.exe`), `HYP.exe`, `HYPHelper.exe`, `vgtray.exe`, `svchost.exe`, `lsass.exe`, `explorer.exe`. Only `2`–`3` kernel/system processes (such as `System`, PID 4) had hidden `exe_path`, and `Registry` returned a non-drive name. Active Vanguard/VALORANT game process remains **NOT RUN** (test last). |
| 4. Zenless Zone Zero vs HoYoPlay launcher process separation | **VERIFIED** | Completely distinct. HoYoPlay runs `HYP.exe` + `HYPHelper.exe` (`D:\New folder\HoYoPlay\1.20.1.392\`). ZZZ runs `ZenlessZoneZero.exe` (`F:\HoYoPlay\games\ZenlessZoneZero Game\ZenlessZoneZero.exe`) alongside `UnityCrashHandler64.exe` and `ZFGameBrowser.exe`. Matching on `process_name="ZenlessZoneZero.exe"` does **not** match HoYoPlay or helper processes, so **no exclusion rule is needed** for process-name matching. (Note: if folder-based matching is added later, `UnityCrashHandler64.exe` and `ZFGameBrowser.exe` should be excluded.) |

## Known Limitations & Open Questions

- Dashboard 14-day activity strip splits days in browser local time while SQLite stores UTC.
- **UNVERIFIED (anti-cheat check):** Confirm from `psutil`'s Windows C implementation whether `create_time` opens a `PROCESS_QUERY_LIMITED_INFORMATION` handle, and if so whether a snapshot-only provider is required before testing VALORANT.
- Typing bare `python` on this machine hits the Microsoft Store app-execution alias stub; use `.venv\Scripts\python.exe` (or `.venv\Scripts\achievement-tracker.exe`) instead.

## Next Actions

1. Finish Step 0 item 2b: leave `achievement-tracker serve --with-monitor` running while closing Zenless Zone Zero (or Lethal Company), confirm "Playing now" clears and `ended session ...` prints ~10s later, and record it here as VERIFIED.
2. Once Step 0 is signed off, begin **Milestone 1: Rules engine (Layer 1)**.
