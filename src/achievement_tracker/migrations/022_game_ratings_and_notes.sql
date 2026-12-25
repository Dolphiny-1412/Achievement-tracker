-- Schema v22: Personal game ratings (1-10) and personal notes per game.

ALTER TABLE games ADD COLUMN user_rating INTEGER CHECK (user_rating IS NULL OR (user_rating >= 1 AND user_rating <= 10));
ALTER TABLE games ADD COLUMN user_notes TEXT;
