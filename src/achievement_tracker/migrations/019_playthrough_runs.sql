-- 019: per-game Replay / Playthrough Runs so players can re-unlock
-- achievements on fresh playthroughs while keeping permanent unlocks and XP
-- completely intact.
CREATE TABLE game_runs (
    id         INTEGER PRIMARY KEY,
    game_id    INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    name       TEXT NOT NULL CHECK (length(trim(name)) > 0),
    active     INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    started_at TEXT NOT NULL,
    ended_at   TEXT
);
CREATE INDEX game_runs_game ON game_runs(game_id, active);

CREATE TABLE game_run_unlocks (
    run_id         INTEGER NOT NULL REFERENCES game_runs(id) ON DELETE CASCADE,
    achievement_id INTEGER NOT NULL REFERENCES achievements(id) ON DELETE CASCADE,
    unlocked_at    TEXT NOT NULL,
    PRIMARY KEY (run_id, achievement_id)
);
