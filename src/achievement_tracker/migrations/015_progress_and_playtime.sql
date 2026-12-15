-- Schema v15: Per-achievement numeric progress (current/target/unit) and
-- per-platform imported playtime (PSN, Steam, Epic, Xbox, GOG) for combined totals.

ALTER TABLE achievements ADD COLUMN progress_current REAL;
ALTER TABLE achievements ADD COLUMN progress_target REAL;
ALTER TABLE achievements ADD COLUMN progress_unit TEXT;

CREATE TABLE IF NOT EXISTS game_platform_playtime (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    playtime_seconds REAL NOT NULL DEFAULT 0 CHECK (playtime_seconds >= 0),
    synced_at TEXT NOT NULL,
    PRIMARY KEY (game_id, platform)
);
