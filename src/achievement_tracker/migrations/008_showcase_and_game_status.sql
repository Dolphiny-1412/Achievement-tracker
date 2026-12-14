-- 008: Pinned trophy showcase on achievements + library status tags on games.

ALTER TABLE games ADD COLUMN status TEXT
    CHECK (status IS NULL OR status IN ('playing', 'completed', 'backlog', 'on_hold', 'dropped'));

ALTER TABLE achievements ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0
    CHECK (pinned IN (0, 1));

ALTER TABLE achievements ADD COLUMN pinned_at TEXT;

CREATE INDEX achievements_pinned ON achievements(pinned, pinned_at) WHERE pinned = 1;
