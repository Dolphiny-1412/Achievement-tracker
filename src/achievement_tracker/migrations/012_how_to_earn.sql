-- Schema v12: Store per-achievement "How to earn" guide / walkthrough text
-- (revealed only once unlocked or explicitly unhidden for spoiler safety).

ALTER TABLE achievements ADD COLUMN how_to_earn TEXT;
ALTER TABLE achievements ADD COLUMN how_to_earn_source TEXT;
