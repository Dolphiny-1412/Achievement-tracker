-- 011: Optional user-customized console/device tags per game (JSON array).
--
-- When NULL, devices are automatically inferred from PC executables/sessions,
-- PSN trophyTitlePlatform (PS5/PS4/PS3/PS Vita), emulators, Xbox, and Retro.
-- When set by the user, stores an explicit JSON array such as ["pc","ps5","mobile"].

ALTER TABLE games ADD COLUMN devices TEXT
    CHECK (devices IS NULL OR json_valid(devices));
