-- 001: initial schema.
-- Timestamps are UTC text in the fixed format YYYY-MM-DDTHH:MM:SS.mmmZ
-- (see timeutil.py), so string comparison orders them correctly.

CREATE TABLE games (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK (length(trim(name)) > 0),
    created_at  TEXT NOT NULL
);

-- How to recognise a game's processes. A rule matches by process name, by
-- full executable path, or both (then both must match). Excluded rules
-- veto a match for that game (for example a launcher that shares a name
-- pattern with the game).
CREATE TABLE game_executables (
    id            INTEGER PRIMARY KEY,
    game_id       INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    process_name  TEXT,
    exe_path      TEXT,
    excluded      INTEGER NOT NULL DEFAULT 0 CHECK (excluded IN (0, 1)),
    created_at    TEXT NOT NULL,
    CHECK (process_name IS NOT NULL OR exe_path IS NOT NULL)
);
CREATE INDEX game_executables_game ON game_executables(game_id);

CREATE TABLE game_aliases (
    id       INTEGER PRIMARY KEY,
    game_id  INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    alias    TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK (length(trim(alias)) > 0)
);

-- A play session. pid + process_create_time identify the process that was
-- being tracked, so a recycled pid is never mistaken for the same process.
CREATE TABLE sessions (
    id                   INTEGER PRIMARY KEY,
    game_id              INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    started_at           TEXT NOT NULL,
    ended_at             TEXT,
    end_reason           TEXT CHECK (end_reason IN ('process_exit', 'interrupted', 'manual')),
    pid                  INTEGER,
    process_create_time  REAL,
    CHECK (ended_at IS NULL OR ended_at >= started_at),
    CHECK ((ended_at IS NULL) = (end_reason IS NULL))
);
-- At most one open session per game, enforced by the database itself.
CREATE UNIQUE INDEX sessions_one_active_per_game ON sessions(game_id) WHERE ended_at IS NULL;
CREATE INDEX sessions_game_started ON sessions(game_id, started_at);
CREATE INDEX sessions_started ON sessions(started_at);

-- Achievement definitions. source says where the definition came from and
-- is never inferred: tracker-native and imported achievements stay distinct.
-- game_id NULL means a global (cross-game) achievement.
CREATE TABLE achievements (
    id           INTEGER PRIMARY KEY,
    game_id      INTEGER REFERENCES games(id) ON DELETE CASCADE,
    key          TEXT NOT NULL CHECK (length(trim(key)) > 0),
    title        TEXT NOT NULL,
    description  TEXT,
    source       TEXT NOT NULL CHECK (source IN (
                     'platform_import', 'community', 'emulator', 'game_connector',
                     'tracker_auto', 'tracker_manual', 'unknown')),
    created_at   TEXT NOT NULL
);
-- ifnull() because UNIQUE treats NULLs as distinct, which would allow
-- duplicate global achievements.
CREATE UNIQUE INDEX achievements_identity ON achievements(ifnull(game_id, 0), source, key);

-- Raw incoming events (from connectors, the rules engine, imports). The
-- idempotency key makes re-delivery of the same event harmless.
CREATE TABLE achievement_events (
    id               INTEGER PRIMARY KEY,
    idempotency_key  TEXT NOT NULL UNIQUE,
    game_id          INTEGER REFERENCES games(id) ON DELETE SET NULL,
    event_type       TEXT NOT NULL CHECK (length(trim(event_type)) > 0),
    source           TEXT NOT NULL CHECK (length(trim(source)) > 0),
    payload          TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(payload)),
    occurred_at      TEXT NOT NULL,
    received_at      TEXT NOT NULL
);
CREATE INDEX achievement_events_game ON achievement_events(game_id, occurred_at);

-- One unlock per achievement: achievement_id is the primary key, so a
-- second unlock attempt fails or is ignored instead of creating a duplicate.
CREATE TABLE achievement_unlocks (
    achievement_id      INTEGER PRIMARY KEY REFERENCES achievements(id) ON DELETE CASCADE,
    unlocked_at         TEXT NOT NULL,
    verification_level  TEXT NOT NULL CHECK (verification_level IN (
                            'platform_verified', 'connector_reported', 'rule_derived',
                            'self_reported', 'unverified')),
    origin              TEXT NOT NULL CHECK (origin IN (
                            'rules_engine', 'connector', 'platform_import', 'emulator', 'manual')),
    event_id            INTEGER REFERENCES achievement_events(id) ON DELETE SET NULL,
    recorded_at         TEXT NOT NULL
);
