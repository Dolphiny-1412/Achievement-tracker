# 01 — Stack and architecture

> Status: describes the code as rebuilt on 2026-12-12 (see `docs/STATUS.md`).
> Sections marked *planned* are design only.

## Decisions (owner-approved)

| Decision | Choice | Why |
|---|---|---|
| Core language | Python 3.12+ | Owner's strongest language; good OS/process libraries; easy to test. |
| Storage | SQLite (WAL) in one file | Zero setup, portable (USB), transactional, one-file backup. |
| UI | Local web UI in a browser tab | No GUI toolkit dependency; a native window wrapper can come later. |
| Process listing | psutil behind a `ProcessProvider` protocol | Cross-platform today; swappable for stricter providers later. |

## The four separate operations

```mermaid
flowchart LR
    A["(a) Game/process detection<br/>processes.py + registry.py + discovery.py"] --> S["Sessions<br/>sessions.py"]
    S --> D["(b) Achievement detection<br/>rules.py"]
    C["Connectors<br/>connector.py"] --> V["(c) Verification<br/>verification.py"]
    V --> R["(d) Recording<br/>events.py + unlocks.py"]
    D --> R
    R --> DB[("SQLite")]
    S --> DB
```

They are separate modules on purpose: a wrong rule can be fixed and re-run over
recorded data; a spoofed connector event fails verification without touching
detection; recording is idempotent so re-delivery is harmless.

## Modules (implemented)

| Module | Responsibility |
|---|---|
| `timeutil.py` | UTC only, fixed-width `YYYY-MM-DDTHH:MM:SS.mmmZ` text so SQL string order = time order. |
| `db.py` | `connect()` (foreign keys ON, WAL, busy timeout), `transaction()` (BEGIN IMMEDIATE), `migrate()` (numbered SQL files, each in one transaction with the `user_version` bump; refuses newer schemas). |
| `migrations/` | `001_initial.sql` .. `004_metadata_and_platforms.sql` (schema v4: games, rules with `install_dir`, sessions with heartbeat, achievements with platform/grade/cached icon paths, `game_external_ids`, events, unlocks). |
| `processes.py` | `ProcessInfo`, `ProcessProvider` protocol, `FakeProcessProvider`, `PsutilProcessProvider`. |
| `registry.py` | Games, aliases, `rename_game()`, `relocate_drive()`, match rules (`process_name`, `exe_path`, `install_dir`, `{DRIVE}:\` portable paths, `excluded`), and `Matcher`. |
| `discovery.py` | Offline read-only scanners (Steam, Epic, GOG, custom folders), 5-tier title waterfall, live unregistered game suggestions, and idempotent registration. |
| `backup.py` | Live online SQLite backup (`conn.backup()`), verified restore with safety backup, and versioned JSON export (`export_version: 1`). |
| `sessions.py` | `SessionTracker.recover()` / `poll()`, `playtime_seconds()`. |
| `events.py` | `record_event()` with idempotency-key dedup. |
| `rules.py`, `rulesets/default_rules.json` | Declarative Layer 1 JSON rule schema, strict validation (no `eval`/user Python), and pure `evaluate_rules()`. |
| `unlocks.py` | Transactional recording (`evaluate_database()`, `record_rule_matches()`, `record_connector_event()`, `list_unlocks()`) with strict provenance. |
| `verification.py` | Pure verification/validation (operation (c)) for untrusted connector NDJSON messages (token, schema, size/depth bounds). |
| `connector.py` | Loopback-only TCP NDJSON server (`127.0.0.1`, per-session 256-bit random token, timeout & connection cap). See `02-connector-protocol.md`. |
| `credentials.py` | Secret lookup (env vars first, then Windows Credential Manager via `advapi32.dll` `ctypes`); zero secrets in repo/DB. |
| `plugins.py` | Plugin manifest validation, closed-set permissions, disabled-by-default state (`<data_dir>/plugins.json`), and out-of-process runner with stripped env. |
| `icons.py` | Local icon cache (`<data_dir>/cache/icons/`), allowlisted HTTPS CDNs, raster magic-byte validation, served same-origin at `/api/icons/...`. |
| `adapters/` | Read-only Layer 3 adapters: `steam.py` (`platform_import`), `retroachievements.py` (`emulator`), `psn.py` (`platform_import` via NPSSO or offline JSON). |
| `cli.py` | `add-game`, `add-rule`, `rename-game`, `relocate-drive`, `list-games`, `scan`, `processes`, `monitor`, `sessions`, `evaluate`, `achievements`, `status`, `backup`, `restore`, `export`, `plugin`, `secret`, `import-steam`, `import-ra`, `connector`, `serve`. |
| `server.py`, `ui/` | Local browser-tab dashboard with achievement views, progress bars, live 1s ticker, and CSRF-protected `POST /api/actions/*`. |
| `paths.py` | Installed (`%LOCALAPPDATA%\AchievementTracker`) vs portable (`<app_root>/data/` when `portable.flag` exists), or `$ACHIEVEMENT_TRACKER_DB`. |

## Key data invariants (enforced by the schema, not just code)

- At most one open session per game: partial unique index on `sessions(game_id) WHERE ended_at IS NULL`.
- `ended_at >= started_at`; `ended_at` and `end_reason` are both set or both NULL.
- `achievements.source` is one of `platform_import, community, emulator, game_connector, tracker_auto, tracker_manual, unknown`.
- One unlock per achievement: `achievement_unlocks.achievement_id` is the PRIMARY KEY.
- Unlocks always carry `verification_level` and `origin` (CHECK-constrained).
- Event payloads must be valid JSON; idempotency keys are UNIQUE.

## Session tracking rules

1. A process matching exactly one game starts/continues that game's session.
   Multi-game matches go to `tracker.pending` and start nothing.
2. Processes are identified by `(pid, create_time)` because Windows recycles pids.
3. A session ends only after the game is missing for `end_grace_seconds` (default 10),
   and `ended_at` is the last time it was seen.
4. A failed process snapshot changes nothing.
5. At startup, open sessions are adopted if the same `(pid, create_time)` is still
   running, otherwise closed as `interrupted` at `last_seen_at`.
6. Playtime counts only observed time (open sessions count to their last heartbeat).

## Dashboard security

- Binds to `127.0.0.1` only; other bind hosts raise.
- `Host` must be `127.0.0.1:<port>` or `localhost:<port>` (DNS-rebinding defence) → else 403.
- Read routes (`/`, `/api/summary`, `/api/sessions`, `/api/achievements`, `/api/csrf`) are strictly GET-only (other methods → 405) and open `PRAGMA query_only` SQLite connections.
- State-changing routes live strictly under `POST /api/actions/*` and require a valid per-session random `X-CSRF-Token` (constant-time check), same-origin `Origin`/`Sec-Fetch-Site`, `Content-Type: application/json`, and <= 16 KiB body.
- CSP `default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'`
  plus `nosniff`, `X-Frame-Options: DENY`, `no-referrer`, `no-store`.
- No external fonts/scripts; UI sets text via `textContent` only.

## Anti-cheat policy

Anti-cheat titles (Vanguard, EAC, BattlEye) get process-list detection only.

> **Open question (UNVERIFIED):** `psutil` reads `exe` via
> `NtQuerySystemInformation` (no process handle), but `create_time` is believed
> to use `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` with a snapshot
> fallback. That is the same access Task Manager uses, but it *is* a handle.
> Before VALORANT testing, confirm from psutil's C source and, if needed, add a
> snapshot-only provider (Toolhelp32 / `NtQuerySystemInformation` only) for
> games on an anti-cheat list.

## Planned (post-core)

- **Anti-cheat handle audit:** verify `psutil` `create_time` C implementation and add a snapshot-only provider if needed before VALORANT testing.
- **Lethal Company BepInEx mod demo** over connector protocol v1 (and optional Windows named-pipe transport).
- **Portable Windows packaging** (embeddable Python bundle) and optional native window wrapper.
