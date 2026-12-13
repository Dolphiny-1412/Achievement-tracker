# 02 — Layer 3 adapters, Windows credentials, and portable packaging

Last updated: 2026-12-13

Confidence labels: **HIGH** (documented by platform/OS specs or verified here),
**MEDIUM** (widely reported community behavior, not live-verified on this PC),
**LOW** (fragile/unofficial or varies per title).

## 1. Steam Web API (read-only import)

- **Key acquisition (HIGH):** Users obtain a personal key at
  `https://steamcommunity.com/dev/apikey` (requires a non-limited Steam account).
  The tracker **never** bundles a shared key; each user supplies their own via
  environment variable (`STEAM_API_KEY`) or Windows Credential Manager.
- **Endpoints (HIGH):**
  - `GET https://api.steampowered.com/ISteamUserStats/GetSchemaForGame/v2/?key=...&appid=...`
    Returns global achievement definitions (`name`, `displayName`, `description`).
    Not affected by user privacy settings.
  - `GET https://api.steampowered.com/ISteamUserStats/GetPlayerAchievements/v1/?key=...&steamid=...&appid=...`
    Returns `playerstats.achievements[]` with `apiname`, `achieved` (`0`/`1`),
    and `unlocktime` (Unix UTC seconds).
- **Profile privacy effects (HIGH):** Since 2018, Steam defaults **Game details**
  to non-public. Both *My Profile* **and** *Game details* must be set to Public
  for `GetPlayerAchievements` to succeed. When private, Steam returns HTTP 403
  or HTTP 500 with `{"playerstats":{"error":"Profile is not public","success":false}}`.
  The adapter must surface an explicit privacy message rather than treating it as
  "0 achievements".
- **Write prohibition (HIGH — non-negotiable):** Steam Web API is strictly
  read-only here; the tracker never calls Steamworks SDK write functions.
  Imported rows are tagged `source='platform_import'`,
  `verification_level='platform_verified'`, `origin='platform_import'`.

## 2. RetroAchievements Web API (read-only import)

- **Key acquisition (HIGH):** Users obtain a personal Web API key from their
  RetroAchievements account settings page and supply it via `RA_API_KEY` or
  Windows Credential Manager.
- **Endpoint (HIGH):**
  `GET https://retroachievements.org/API/API_GetGameInfoAndUserProgress.php?u=<user>&g=<game_id>&y=<api_key>`
  Returns an `Achievements` map keyed by achievement ID containing `ID`, `Title`,
  `Description`, `DateEarned`, and `DateEarnedHardcore` (`YYYY-MM-DD HH:MM:SS` UTC).
- **Provenance:** Imported rows are tagged `source='emulator'`,
  `verification_level='platform_verified'`, `origin='emulator'`.

## 3. PlayStation PC games & other emulators/consoles

- **PlayStation PC games (MEDIUM):** PlayStation Studios titles on PC
  (*God of War*, *Horizon Zero Dawn*, *Ghost of Tsushima*, etc.) expose Steam
  achievements on Steam (readable via the Steam adapter above). Newer titles
  include a PlayStation PC overlay for PSN Trophies, but Sony offers no public
  official Trophy read API — unofficial tools rely on scraping an `NPSSO` session
  cookie, which is brittle and carries account-security risk. Decision: **do not**
  build an NPSSO scraper; use Layer 1 + Steam import.
- **Other emulators/consoles (HIGH/MEDIUM):**
  - RetroArch, DuckStation (PS1), PCSX2 (PS2), PPSSPP (PSP), Dolphin (GC/Wii),
    and melonDS integrate directly with **RetroAchievements** (HIGH), so one
    RetroAchievements adapter covers a wide range of classic consoles.
  - Emulators without RA support (e.g., Switch / Wii U / PS3 standalone setups)
    vary per emulator and have no unified cloud read API (MEDIUM) → use Layer 1
    session rules or per-game save/log file readers (Layer 2).

## 4. Secure credential storage on Windows

- **No secrets in the repo (non-negotiable):** API keys are never written to
  config files inside the repo, SQLite tables, or JSON exports.
- **Windows Credential Manager via `advapi32.dll` (HIGH):** Win32 exposes
  `CredWriteW`, `CredReadW`, and `CredDeleteW` (`CRED_TYPE_GENERIC`,
  `CRED_PERSIST_LOCAL_MACHINE` / `CRED_PERSIST_ENTERPRISE`), callable directly
  through Python's built-in `ctypes` with **zero third-party packages**. Secrets
  are encrypted by Windows under the logged-in user's DPAPI master key and
  appear in Windows Control Panel → Credential Manager.
- **Portable-mode caveat (HIGH):** Credentials stored in Windows Credential
  Manager are bound to that Windows PC/user and intentionally do **not** travel
  on a USB drive. On a second PC, users either set environment variables
  (`STEAM_API_KEY` / `RA_API_KEY`) or re-save the key locally — avoiding
  accidental key theft if a USB stick is lost.

## 5. Plugin isolation & permissions

- **Disabled by default:** Every adapter plugin declares a JSON manifest
  (`manifest.json`) listing its `id`, `name`, `version`, `entrypoint`,
  `permissions` (closed set: `network:steam`, `network:retroachievements`,
  `read_files`), and `trust` (`builtin` or `external`).
- **Explicit enablement:** Plugins stay disabled until explicitly enabled in the
  user's runtime plugin state file (`<data_dir>/plugins.json`, outside the repo).
- **Out-of-process execution for untrusted/external plugins:** External adapters
  run in a **separate subprocess** with minimal environment variables, a strict
  timeout, and validated NDJSON stdout — they never receive direct SQLite access.
  Every emitted item passes through verification before recording.

## 6. Portable packaging & existing open-source trackers

- **Portable packaging on Windows (MEDIUM):**
  - *Embeddable Python ZIP + `.venv`/site-packages + `launch.bat`*: transparent,
    small (~25–40 MB), easy to inspect, and rarely triggers Windows Defender
    false positives. Recommended first choice for Milestone 6.
  - *PyInstaller single-file `.exe`*: convenient one-file UX, but unsigned
    PyInstaller binaries frequently trigger Windows Defender / SmartScreen
    warnings.
- **Existing open-source trackers to learn from (MEDIUM):**
  - *Playnite* (MIT, C#/WPF): strong reference for library scanners, metadata
    plugins, and play-time tracking across launchers.
  - *SuccessStory* (Playnite plugin): demonstrates how fragile scraping closed
    platforms (Epic/PSN/EA) is compared to official read APIs (Steam/RA).
  - *RetroAchievements / rcheevos* (MIT, C): gold standard for verifiable
    emulator achievement hashes and server-side unlock validation.
