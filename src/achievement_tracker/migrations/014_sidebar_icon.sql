-- Schema v14: Store compact square shortcut icon separately for the sidebar list
-- while keeping games.icon_path as the full HD cover/banner image for the Game Page.

ALTER TABLE games ADD COLUMN sidebar_icon_path TEXT;
