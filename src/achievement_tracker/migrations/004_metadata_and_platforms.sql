-- 004: achievement metadata (platform, grade, locally cached icons) and
-- cross-platform game external IDs.
--
-- Why this design:
-- * One unified game (e.g. Zenless Zone Zero or ELDEN RING) can link to PC
--   executables AND external platform IDs (Steam AppID, PSN npCommunicationId,
--   RetroAchievements game ID) at the same time. Console-only games simply
--   have external IDs and zero rows in game_executables.
-- * icon_path / icon_locked_path store relative paths inside the local cache
--   (<data_dir>/cache/icons/...) so the dashboard stays 100% offline with
--   strict CSP (img-src 'self').

ALTER TABLE achievements ADD COLUMN platform TEXT;
ALTER TABLE achievements ADD COLUMN grade TEXT CHECK (grade IS NULL OR grade IN ('bronze', 'silver', 'gold', 'platinum'));
ALTER TABLE achievements ADD COLUMN icon_path TEXT;
ALTER TABLE achievements ADD COLUMN icon_locked_path TEXT;
ALTER TABLE achievements ADD COLUMN icon_url TEXT;
ALTER TABLE achievements ADD COLUMN icon_locked_url TEXT;

CREATE TABLE game_external_ids (
    id           INTEGER PRIMARY KEY,
    game_id      INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    platform     TEXT NOT NULL CHECK (platform IN ('steam', 'psn', 'retroachievements', 'xbox', 'gog', 'epic')),
    external_id  TEXT NOT NULL CHECK (length(trim(external_id)) > 0),
    extra        TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(extra)),
    created_at   TEXT NOT NULL,
    UNIQUE (platform, external_id)
);
CREATE INDEX game_external_ids_game ON game_external_ids(game_id);
