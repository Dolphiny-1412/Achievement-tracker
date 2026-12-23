-- Schema v20: Custom game collections & zero-account friend profile snapshots.

CREATE TABLE IF NOT EXISTS game_collections (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    color       TEXT NOT NULL DEFAULT 'accent',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS game_collection_items (
    collection_id  INTEGER NOT NULL REFERENCES game_collections(id) ON DELETE CASCADE,
    game_id        INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    added_at       TEXT NOT NULL,
    PRIMARY KEY (collection_id, game_id)
);

CREATE INDEX IF NOT EXISTS idx_game_collection_items_game
    ON game_collection_items (game_id);

CREATE TABLE IF NOT EXISTS friend_profiles (
    id             INTEGER PRIMARY KEY,
    display_name   TEXT NOT NULL UNIQUE COLLATE NOCASE,
    exported_at    TEXT NOT NULL,
    level          INTEGER NOT NULL DEFAULT 1,
    rank_title     TEXT NOT NULL DEFAULT 'Explorer',
    total_xp       INTEGER NOT NULL DEFAULT 0,
    total_unlocked INTEGER NOT NULL DEFAULT 0,
    platinums      INTEGER NOT NULL DEFAULT 0,
    games_count    INTEGER NOT NULL DEFAULT 0,
    snapshot_json  TEXT NOT NULL,
    imported_at    TEXT NOT NULL
);
