-- 018: allow unlinking wrong store matches and disabling automatic Steam/PSN
-- title matching for standalone/external games that share a name with a
-- different store game.
ALTER TABLE games ADD COLUMN disable_auto_match INTEGER NOT NULL DEFAULT 0 CHECK (disable_auto_match IN (0, 1));
