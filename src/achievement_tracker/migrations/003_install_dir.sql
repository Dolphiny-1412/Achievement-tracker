-- 003: install_dir rules on game_executables.
-- Many modern games (Unreal *-Win64-Shipping.exe, nested bin/x64 binaries,
-- multi-executable games) are matched more reliably by their install folder
-- combined with exclusion rules for crash handlers/launchers than by guessing
-- a single executable filename.
-- SQLite cannot alter an existing table-level CHECK constraint in place, so
-- game_executables is rebuilt cleanly inside this migration's transaction.

CREATE TABLE game_executables_new (
    id            INTEGER PRIMARY KEY,
    game_id       INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    process_name  TEXT,
    exe_path      TEXT,
    install_dir   TEXT,
    excluded      INTEGER NOT NULL DEFAULT 0 CHECK (excluded IN (0, 1)),
    created_at    TEXT NOT NULL,
    CHECK (process_name IS NOT NULL OR exe_path IS NOT NULL OR install_dir IS NOT NULL)
);

INSERT INTO game_executables_new (id, game_id, process_name, exe_path, install_dir, excluded, created_at)
SELECT id, game_id, process_name, exe_path, NULL, excluded, created_at
FROM game_executables;

DROP TABLE game_executables;
ALTER TABLE game_executables_new RENAME TO game_executables;
CREATE INDEX game_executables_game ON game_executables(game_id);
