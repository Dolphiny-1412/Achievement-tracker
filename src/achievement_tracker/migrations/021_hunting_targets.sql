-- Schema v21: Trophy Hunter "Currently Hunting" target pins on achievements.

ALTER TABLE achievements ADD COLUMN hunting INTEGER NOT NULL DEFAULT 0;
ALTER TABLE achievements ADD COLUMN hunting_at TEXT;

CREATE INDEX IF NOT EXISTS idx_achievements_hunting
    ON achievements(hunting) WHERE hunting = 1;
