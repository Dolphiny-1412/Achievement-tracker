-- 006: hidden achievement flags, spoiler-free missable/tag metadata, and
-- progressive 3-tier spoiler-free hints.
--
-- Why this design:
-- * Steam, PSN, and shadPS4 all mark secret/hidden achievements. Storing
--   is_hidden lets the UI mask locked secret achievements by default so
--   players are never spoiled accidentally.
-- * achievement_hints separates guidance into Tier 1 (zero-spoiler nudge),
--   Tier 2 (specific direction), and Tier 3 (exact requirement) so the API
--   only sends the tier the user explicitly asks to reveal.

ALTER TABLE achievements ADD COLUMN is_hidden INTEGER NOT NULL DEFAULT 0 CHECK (is_hidden IN (0, 1));
ALTER TABLE achievements ADD COLUMN missable INTEGER NOT NULL DEFAULT 0 CHECK (missable IN (0, 1));
ALTER TABLE achievements ADD COLUMN hint_tags TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(hint_tags));

CREATE TABLE achievement_hints (
    id              INTEGER PRIMARY KEY,
    achievement_id  INTEGER NOT NULL REFERENCES achievements(id) ON DELETE CASCADE,
    tier            INTEGER NOT NULL CHECK (tier IN (1, 2, 3)),
    hint_text       TEXT NOT NULL CHECK (length(trim(hint_text)) > 0),
    source          TEXT NOT NULL DEFAULT 'user' CHECK (source IN ('user', 'community_pack', 'builtin')),
    updated_at      TEXT NOT NULL,
    UNIQUE (achievement_id, tier)
);
CREATE INDEX achievement_hints_ach ON achievement_hints(achievement_id, tier);
