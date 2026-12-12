-- 002: session heartbeat.
-- last_seen_at is updated on every poll while the game runs. After a crash
-- or power loss, an open session is closed at its last heartbeat instead of
-- at "now", so a laptop that slept for a week does not gain a week of playtime.

ALTER TABLE sessions ADD COLUMN last_seen_at TEXT;

UPDATE sessions SET last_seen_at = coalesce(ended_at, started_at) WHERE last_seen_at IS NULL;
