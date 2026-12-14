-- 009: Differentiate real games from non-game utilities/launchers ('game' vs 'app').
--
-- Entries marked 'app' (such as Wallpaper Engine, Desktop Mate, or game launchers)
-- stay in SQLite without deleting history, but are excluded from game counts,
-- playtime totals, active session detection, and XP/mastery calculations.

ALTER TABLE games ADD COLUMN category TEXT NOT NULL DEFAULT 'game'
    CHECK (category IN ('game', 'app'));

CREATE INDEX games_category ON games(category);

UPDATE games
SET category = 'app'
WHERE lower(trim(name)) IN (
    'wallpaper engine',
    'desktop mate',
    'minecraft launcher',
    'lossless scaling',
    'borderless gaming',
    'steamvr',
    'vtube studio',
    'crosshair x',
    'obs studio',
    'blender',
    'aseprite',
    'soundpad',
    'fxsound',
    'voicemod',
    'lively wallpaper',
    'live2dviewerex',
    'translucenttb',
    'rainmeter',
    'wemod',
    'cheat engine',
    'playnite',
    'hoyoplay',
    'riot client',
    'battle.net',
    'ea app',
    'ubisoft connect',
    'gog galaxy',
    'epic games launcher',
    'xbox app',
    'steamworks common redistributables'
)
   OR lower(trim(name)) LIKE '% launcher'
   OR lower(trim(name)) LIKE '% redistributable'
   OR lower(trim(name)) LIKE '% redistributables'
   OR lower(trim(name)) LIKE '% dedicated server';
