-- 017: Per-game hidden flag so unwanted titles/demos/apps can be hidden from
-- the profile, library, XP/mastery, sessions, and global achievement lists
-- without deleting any history, and unhidden anytime.

ALTER TABLE games ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0
    CHECK (hidden IN (0, 1));

CREATE INDEX games_hidden ON games(hidden);
