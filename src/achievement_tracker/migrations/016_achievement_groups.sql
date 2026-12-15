-- Schema v16: Official achievement/trophy groups (Base Game vs DLC / Chapters).

ALTER TABLE achievements ADD COLUMN group_id TEXT;
ALTER TABLE achievements ADD COLUMN group_name TEXT;
ALTER TABLE achievements ADD COLUMN is_dlc INTEGER NOT NULL DEFAULT 0 CHECK (is_dlc IN (0, 1));
