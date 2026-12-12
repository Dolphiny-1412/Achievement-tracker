# 01 — Feasibility matrix

> Rebuilt 2026-12-12. Confidence labels: **HIGH** (well-documented / verified here),
> **MEDIUM** (widely reported, not verified here), **LOW** (plausible, needs research).
> Nothing in this file is a test result unless it says VERIFIED.

## How games track achievements, and what the tracker can do

| Mechanism | Where progress lives | Tracker read path | Layer | Confidence |
|---|---|---|---|---|
| Any game (process only) | Nowhere game-side | Process list → sessions → tracker-native rules | 1 | HIGH (session tracking VERIFIED with a stand-in process, see STATUS) |
| Steam SDK achievements | Steam servers | Steam Web API `ISteamUserStats/GetPlayerAchievements` + `GetSchemaForGame`, read-only, user key, public game details needed | 3 | MEDIUM |
| Epic / GOG / Xbox / PSN SDKs | Platform servers | Varies; often no stable public read API | 3 | LOW (unresearched) |
| Save / config / registry flags | Game's own files | Save/log reader connector (read-only file access) | 2 | MEDIUM (per game) |
| Mod hooks (BepInEx, etc.) | In the modded game | Mod emits events over the connector protocol | 2 | MEDIUM |
| Emulator memory (RetroAchievements) | RA servers + emulator | RetroAchievements Web API (read-only) | 3 | MEDIUM |
| Server-side account progress (live-service games) | Publisher servers | Usually none, sometimes an official API | 3 | LOW |
| No achievement system | — | Layer 1 rules only | 1 | HIGH |

## Owner's test games

| Game | Detection plan | Achievement plan | Notes / confidence |
|---|---|---|---|
| Lethal Company | Process name (check Task Manager → Details; expected `Lethal Company.exe`, UNVERIFIED) | Layer 1 now; Layer 2 BepInEx mod later via connector protocol | Unity + BepInEx is common for it: MEDIUM |
| Zenless Zone Zero | `process_name="ZenlessZoneZero.exe"` (VERIFIED); no exclusion rule needed for HoYoPlay (`HYP.exe` / `HYPHelper.exe`) | Layer 1 only (server-side progress) | VERIFIED on Windows: `psutil` sees full `exe_path` (`F:\HoYoPlay\games\ZenlessZoneZero Game\ZenlessZoneZero.exe`); sidecar processes are `UnityCrashHandler64.exe` and `ZFGameBrowser.exe` (exclude if folder matching is ever added). Treat as process-list only. |
| Elden Ring Nightreign | Process name | Layer 1; optional Steam import | Uses Easy Anti-Cheat (MEDIUM) → process-list only |
| VALORANT | Process name only | Layer 1 only | Riot Vanguard (kernel anti-cheat). `vgtray.exe` VERIFIED running on the owner's laptop. Test last. |

## Hard limits (by design)

- Never write official achievements, never inject code, never read or write game
  memory of online/anti-cheat games, never bypass DRM.
- Memory reader and screen observer connectors are design-only and off by default.

## Still unresearched

Steam key acquisition and profile-privacy effects; PlayStation PC titles; other
emulators/consoles; secure credential storage on Windows (Credential Manager / DPAPI);
portable packaging; existing open-source trackers to learn from.
