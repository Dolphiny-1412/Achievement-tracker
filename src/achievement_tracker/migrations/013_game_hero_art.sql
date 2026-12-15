-- Schema v13: Store official wide Game Page hero banner artwork separately from
-- sidebar/cover icons (e.g. Steam 1920x620 library_hero.jpg).

ALTER TABLE games ADD COLUMN hero_path TEXT;
