-- 007: global achievement rarity percentage (0.0 to 100.0).
--
-- Why this exists:
-- * Steam exposes official global unlock percentages via
--   GetGlobalAchievementPercentagesForApp/v2 (no API key required) and PSN
--   returns trophyEarnedRate on every trophy.
-- * Storing rarity_percent locally enables instant offline sorting from
--   rarest (Ultra Rare) to most common, falling back gracefully to trophy
--   grade (Platinum -> Gold -> Silver -> Bronze) when a game has no global %.

ALTER TABLE achievements ADD COLUMN rarity_percent REAL
    CHECK (rarity_percent IS NULL OR (rarity_percent >= 0.0 AND rarity_percent <= 100.0));
