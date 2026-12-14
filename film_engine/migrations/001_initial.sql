CREATE TABLE films (
 id INTEGER PRIMARY KEY, uri TEXT UNIQUE, title TEXT NOT NULL, year INTEGER,
 normalized TEXT NOT NULL, watched INTEGER NOT NULL DEFAULT 0,
 imdb_id TEXT, tmdb_id INTEGER, match_method TEXT, confidence REAL,
 verified_at TEXT, metadata TEXT NOT NULL DEFAULT '{}',
 cast_coverage TEXT, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX films_identity ON films(normalized, year);
CREATE INDEX films_imdb ON films(imdb_id);
CREATE TABLE film_uris (uri TEXT PRIMARY KEY, film_id INTEGER NOT NULL REFERENCES films(id));
CREATE TABLE people (id TEXT PRIMARY KEY, name TEXT, imdb_id TEXT, tmdb_id INTEGER);
CREATE TABLE film_credits (
 film_id INTEGER REFERENCES films(id), person_id TEXT REFERENCES people(id),
 role TEXT, source TEXT, billing INTEGER, characters TEXT,
 estimated_tier TEXT, classification_method TEXT, confidence REAL,
 PRIMARY KEY(film_id,person_id,role,source)
);
CREATE INDEX credits_person ON film_credits(person_id);
CREATE TABLE personal_ratings (
 film_id INTEGER PRIMARY KEY REFERENCES films(id), rating REAL NOT NULL CHECK(rating BETWEEN 0.5 AND 5),
 preference REAL NOT NULL CHECK(preference BETWEEN 0.5 AND 5), rated_at TEXT, source TEXT NOT NULL
);
CREATE TABLE diary_entries (
 id INTEGER PRIMARY KEY, film_id INTEGER NOT NULL REFERENCES films(id),
 identity TEXT NOT NULL UNIQUE, guid TEXT UNIQUE, content_hash TEXT, watched_on TEXT,
 published_at TEXT, rating REAL, rewatch INTEGER, tags TEXT, source TEXT NOT NULL
);
CREATE INDEX diary_film_date ON diary_entries(film_id,watched_on);
CREATE TABLE reviews (entry_id INTEGER PRIMARY KEY REFERENCES diary_entries(id) ON DELETE CASCADE, body TEXT NOT NULL);
CREATE TABLE watchlist (film_id INTEGER PRIMARY KEY REFERENCES films(id), added_on TEXT);
CREATE TABLE liked_films (film_id INTEGER PRIMARY KEY REFERENCES films(id), added_on TEXT);
CREATE TABLE external_ratings (
 film_id INTEGER REFERENCES films(id), source TEXT, rating REAL, votes INTEGER,
 updated_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(film_id,source)
);
CREATE TABLE streaming_availability (
 film_id INTEGER REFERENCES films(id), region TEXT, provider TEXT, kind TEXT, url TEXT,
 refreshed_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(film_id,region,provider,kind)
);
CREATE TABLE metadata_sources (
 film_id INTEGER REFERENCES films(id), source TEXT, payload TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(film_id,source)
);
CREATE TABLE match_candidates (
 film_id INTEGER REFERENCES films(id), imdb_id TEXT, method TEXT, confidence REAL,
 PRIMARY KEY(film_id,imdb_id)
);
CREATE TABLE manual_overrides (
 film_id INTEGER REFERENCES films(id), person_id TEXT NOT NULL DEFAULT '', field TEXT,
 value TEXT NOT NULL, source TEXT NOT NULL, verified_at TEXT, PRIMARY KEY(film_id,person_id,field)
);
CREATE TABLE sync_history (
 id INTEGER PRIMARY KEY, operation TEXT NOT NULL, started_at TEXT NOT NULL,
 finished_at TEXT, status TEXT NOT NULL, detail TEXT
);
CREATE TABLE dataset_versions (dataset TEXT PRIMARY KEY, version TEXT, bytes INTEGER, processed_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE actor_statistics (period TEXT, subject TEXT, rank INTEGER, score REAL, details TEXT, PRIMARY KEY(period,subject));
CREATE TABLE director_statistics (period TEXT, subject TEXT, rank INTEGER, score REAL, details TEXT, PRIMARY KEY(period,subject));
CREATE TABLE genre_statistics (period TEXT, subject TEXT, rank INTEGER, score REAL, details TEXT, PRIMARY KEY(period,subject));
CREATE TABLE other_statistics (category TEXT, period TEXT, subject TEXT, rank INTEGER, score REAL, details TEXT, PRIMARY KEY(category,period,subject));
CREATE TABLE recommendation_history (
 film_id INTEGER REFERENCES films(id), recommended_on TEXT, score REAL, explanation TEXT, confidence REAL,
 PRIMARY KEY(film_id,recommended_on)
);
CREATE TABLE checkpoints (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE legacy_rows (book TEXT, tab TEXT, digest TEXT, payload TEXT, PRIMARY KEY(book,tab,digest));
