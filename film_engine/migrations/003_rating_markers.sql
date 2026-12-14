ALTER TABLE personal_ratings ADD COLUMN plus_marker INTEGER NOT NULL DEFAULT 0 CHECK(plus_marker IN (0,1));
UPDATE personal_ratings SET plus_marker=1 WHERE preference>rating;
