-- 005: Game cover / icon metadata on the games table (100% locally cached).
ALTER TABLE games ADD COLUMN icon_url TEXT;
ALTER TABLE games ADD COLUMN icon_path TEXT;
