ALTER TABLE diary_entries ADD COLUMN active INTEGER NOT NULL DEFAULT 1;
CREATE INDEX diary_active_watched ON diary_entries(active,watched_on,film_id);
