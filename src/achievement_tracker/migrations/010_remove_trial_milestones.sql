-- 010: Remove starter trial playtime milestones (tracker_auto) from live libraries.
--
-- The tracker now focuses on real game achievements (Steam, PSN, GOG, emulators,
-- watched local achievement files, and game connectors) rather than placeholder
-- playtime milestones like "First Launch" or "Getting Started".

DELETE FROM achievements WHERE source = 'tracker_auto';
