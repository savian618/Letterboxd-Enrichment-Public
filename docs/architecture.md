# Architecture

## Sources and identity

`ingestion.py` reads supported ZIP members by filename and preserves dated viewings, ratings, tags, reviews, watchlist membership, and likes. It uses available full Letterboxd slugs and short URLs, with normalized title and year as a fallback. Repeated viewings keep separate diary rows. RSS adds and edits entries using stable GUIDs and content hashes. Dated historical diary rows that disappear from a newer authoritative export are marked inactive when both diary and review members are present. Missing members leave the corresponding history in place.

`legacy.py` understands the Master and Registry layouts observed in Drive. It copies historical spreadsheet rows into SQLite with source and row hashes, and maps the source’s editorial role tiers and verified film IDs. Both Google files remain source documents. The scraper-free sync uses ZIP and RSS only.

RSS is a recent window. A current ZIP is needed for authoritative reconciliation. Identity based on title and year can be ambiguous for same-year films that lack a canonical slug. Duplicate and ambiguous identities are visible in the quality report or enrichment queue.

## Enrichment

IMDb gzip files are processed one at a time. The pipeline keeps candidate titles and selected credits in memory, with a SQLite transaction encompassing the bulk refresh. Verified IDs and confirmed TMDB external IDs precede title evidence. Exact normalized primary, original, and alternate titles with matching release years can be accepted if they have a sufficient margin over alternatives. Fuzzy and year-tolerant candidates remain reviewable. Some spelling changes evade token-based fuzzy retrieval.

The IMDb data version and compressed size are written per dataset. TMDB can add its listed cast, plot, genres, countries, original language, images, keyword data, audience ratings, and regional streaming providers. The IMDb and TMDB credit sources and coverage labels are retained. Missing values are left blank or null. Missing collections may be represented by the absence of rows. TMDB search requires an unambiguous returned movie and does not query TMDB for television records.

## Scoring

- Original ratings remain on their 0.5–5 scale. A matching plus marker in a review adds the configured increment to the preference score, capped at five.
- Performer ranks use one observation per film. Lead, major supporting, supporting, minor, and cameo are weighted 1, 0.75, 0.5, 0.25, and 0. Role overrides take precedence. Billing estimates carry explicit lower confidence. Cameos have no weight.
- The rating score is the adjusted weighted mean shrunk toward the cohort’s overall adjusted average, with a default five-film prior. The high-rating component uses an analogous smoothed share and a raw 4.5-star cutoff. Volume is logarithmic up to 30 effective films. Consistency is the shrunk average minus weighted standard deviation, floored at zero. The rewatch component uses films with dated records and treats an explicit rewatch flag as affirmative evidence.
- Components are normalized to 0–100 and combined using the configured 40/25/20/10/5 weights. Missing diary evidence removes the rewatch component and proportionally redistributes its weight. Main actor rankings require five distinct rated films, and emerging ranks require two through four.
- Annual views use viewings from the selected year and dated personal ratings. Lifetime reports use current personal ratings. Audience gaps compare original personal ratings against audience ratings converted from ten to five stars.
- Recommendations use observed creator, genre, theme, country, and language preferences, with small contributions from likes, rewatches, and simple review vocabulary. They favor confirmed recent subscription availability, optionally allow the advertising tier, apply a seasonal horror preference in October, and diversify across genres. A 30-day history dampens repetition. The confidence score reflects observed evidence. The engine has no runtime cutoff.

## Performer leaderboards

Lifetime actor affinity requires five rated, weighted appearances. The five configured weights are 40:10:25:10:5 for Bayesian rating, viewing volume, 4.5-star frequency, consistency, and documented rewatches. Available weights are normalized to 100%. The score does not depend on how recently a film was watched.

Contemporary affinity uses the same formula for films released in the current calendar year or the previous four calendar years. It requires at least two rated titles. Viewing dates remain available to distinguish repeat viewings.

Quality-only sorts by the Bayesian role-weighted rating with a minimum of two rated titles. Emerging favorites apply the same quality measure to two through four rated titles. Most-watched sorts by distinct watched titles with weighted, non-cameo credits and includes unrated titles.

A conservative review rule recognizes explicit actor names connected to favorable performance language. It applies a configurable preference adjustment of up to 0.15 stars per film and performer, once, capped at five. It leaves the original film rating and the raw high-rating threshold intact, and exports only the associated title. The rule can miss nicknames, pronouns, sarcasm, and complex praise.

## Publishing

The Master receives bounded reporting views with stable row identifiers. When a name is already in use by legacy data, the new view uses an `Engine ` prefix. The publisher compares generated values to remote values and sends changed rows through the raw values API. Reviews use literal strings. Edit inputs in Manual Overrides and source sheets. Weekly jobs read manual corrections before enrichment.

The default publish command updates Film Catalog and Sync Status and ensures Manual Overrides exists. Use `publish --full` or `publish --actors-only` for an explicit report refresh. Local analytics remain available through SQLite and the CLI.
