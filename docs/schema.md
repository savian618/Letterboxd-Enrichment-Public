# SQLite schema

Migrations in `film_engine/migrations` advance `PRAGMA user_version` in numbered order. Every database connection enables foreign keys. Restore checks the snapshot hash, schema version, SQLite integrity, and foreign keys.

| Tables | Role |
| --- | --- |
| `films`, `film_uris` | Stable internal film keys, source aliases, external IDs, match evidence, merged metadata and cast coverage |
| `people`, `film_credits` | Source person identities and per-film cast or crew credits, billing and estimated role evidence |
| `personal_ratings` | Latest original and adjusted rating per film |
| `diary_entries`, `reviews` | Distinct source events with RSS GUID, payload hash, dates, source flags and review text |
| `watchlist`, `liked_films` | Current memberships and recorded dates |
| `external_ratings`, `streaming_availability` | Provider scores, vote counts, regional availability, and refresh timestamps |
| `metadata_sources`, `match_candidates`, `manual_overrides` | Source provenance, pending match evidence, manual IDs and role tiers or weights |
| `sync_history`, `dataset_versions`, `checkpoints` | Operational state, success and partial-failure details, processed archives and datasets |
| `actor_statistics`, `director_statistics`, `genre_statistics`, `other_statistics` | Materialized ranks by period, keyed by person or category |
| `recommendation_history` | Dated recommendations with explanation, score and confidence |
| `legacy_rows` | Append-only hashed record of imported historical spreadsheet values |

Foreign keys prevent orphan credits or diary rows. Write transactions keep individual refreshes consistent. Scheduled jobs share one Actions concurrency group. Perform manual local restore with other writers closed.
