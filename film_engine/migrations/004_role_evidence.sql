ALTER TABLE manual_overrides ADD COLUMN confidence REAL CHECK(confidence BETWEEN 0 AND 1);
ALTER TABLE manual_overrides ADD COLUMN method TEXT;
