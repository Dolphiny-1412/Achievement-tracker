# 02 — Connector protocol (v1) and threat model

Status: implemented in Milestone 2 (loopback TCP + per-session random token).
Windows named pipes remain a planned optional transport for later.

## Purpose

Layer 2 connectors (game mods such as a Lethal Company BepInEx plugin, save/log
readers, or the fake test game in `fixtures/test_game.py`) report in-game events
to the tracker locally without touching game memory from the tracker process and
without requiring internet access.

To keep the four tracker operations strictly separate:

1. **Transport (`connector.py`)** accepts loopback TCP lines and handles socket limits.
2. **Verification (`verification.py` — operation (c))** checks line size, JSON shape,
   protocol version, per-session token (constant-time), and strict field schemas.
3. **Recording (`unlocks.py` + `events.py` — operation (d))** resolves a registered game,
   records the deduplicated event by `idempotency_key`, and records any
   `game_connector` unlock inside one SQLite transaction.

## Wire protocol (v1)

- **Transport:** TCP bound strictly to `127.0.0.1` (default port `8766`, or `0` for an
  ephemeral port in tests).
- **Framing:** Newline-delimited UTF-8 JSON (NDJSON), one request per line, max
  **16,384 bytes** per line, **5-second** read timeout.
- **Request fields:**
  - `protocol_version`: integer `1` (required)
  - `token`: per-session random hex string (required)
  - `connector_id`: non-empty identifier (e.g. `"lethal-company-bepinex"`, `"test-game-v1"`)
  - `event_type`: one of `"ping"`, `"custom_event"`, `"achievement_unlock"`
  - `idempotency_key`: required for `"custom_event"` and `"achievement_unlock"` (max 200 chars)
  - `game`: registered game name or alias (required for `"custom_event"` and `"achievement_unlock"`)
  - `occurred_at`: optional UTC ISO timestamp (`YYYY-MM-DDTHH:MM:SS.mmmZ`)
  - `payload`: optional JSON object (bounded depth and size)
  - For `"achievement_unlock"` only: `achievement_key` (required), `title` (required),
    `description` (optional)
- **Unknown fields are rejected** so protocol typos fail loudly instead of silently.
- **Response:** One JSON line with `ok`, `status` (`"ok"`, `"accepted"`, `"duplicate"`,
  `"unauthorized"`, `"invalid"`, `"unknown_game"`, `"error"`), and IDs/error detail.

## Threat-model review

### 1. Spoofed local events
- **Threat:** Another program running under the same Windows user account could
  connect to `127.0.0.1:<port>` and claim arbitrary in-game achievements.
- **Mitigations:**
  1. Every connector server session requires a 256-bit cryptographically random token
     (`secrets.token_hex(32)`), verified in constant time (`hmac.compare_digest`)
     before any database lookup.
  2. Even with a valid token, connector unlocks are always stamped
     `source='game_connector'`, `verification_level='connector_reported'`,
     `origin='connector'` — they can **never** claim `platform_verified` or overwrite
     `tracker_auto` / `platform_import` achievements.
  3. Connectors can only record against **already registered** games; unknown game
     names are rejected (`unknown_game`).
- **Residual risk (accepted honestly):** A malicious process running as the same OS
  user that can read the session token (or attach to the game mod itself) can forge
  `connector_reported` events. This is why `verification_level` distinguishes
  `connector_reported` from `platform_verified`.

### 2. Local port abuse (browser cross-origin, DoS, port hijacking)
- **Threat:** A malicious webpage could attempt to send `fetch()`/`POST` traffic to
  `127.0.0.1:8766`, or a buggy/malicious local process could open thousands of idle
  connections or huge payloads to hang the tracker, or bind the same port.
- **Mitigations:**
  1. Loopback-only bind (`127.0.0.1`); `make_connector_server` refuses any non-loopback host.
  2. `allow_reuse_address = False` prevents silent port sharing.
  3. Strict **16 KiB** max line length (oversized lines are rejected and closed immediately).
  4. **5-second** per-connection socket timeout prevents slowloris stalls.
  5. Bounded concurrent connection semaphore (**16** simultaneous clients) prevents thread exhaustion.
  6. Browser HTTP requests (`GET / HTTP/1.1` / `POST / HTTP/1.1`) fail JSON parsing on
     byte 1 and close the socket immediately without touching SQLite.

### 3. Token leakage
- **Threat:** The session token could leak into Git, SQLite event logs, crash dumps,
  or world-readable files.
- **Mitigations:**
  1. Tokens are generated fresh in memory per server run and are **never** stored in
     SQLite (`achievement_events.payload` never receives the `token` field) and never
     written inside the repository.
  2. If a handshake file is requested (`--handshake-file`), it lives in a runtime
     location outside the repo and is deleted on clean server shutdown.
  3. On Windows, a later **named pipe** transport (`\\.\pipe\...`) with a current-user
     security descriptor (DACL) can tighten local IPC further without changing the
     JSON message schema or verification layer.
