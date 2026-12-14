# Savian’s Letterboxd Intelligence Engine

A private Python application that reconciles Letterboxd records, filters IMDb’s official datasets, ranks film preferences, and recommends watchlist titles. SQLite stores the full collection. Google Sheets publishes reporting views and accepts corrections. GitHub Actions can run it while your Mac is asleep.

## Run locally

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test,oauth]'
python -m pytest
python -m film_engine validate --endpoints
python -m film_engine import /path/to/letterboxd-export.zip
python -m film_engine sync
python -m film_engine enrich --full
python -m film_engine --output state/top-performers.json rank
python -m film_engine --output state/top-directors.json rank --kind director
python -m film_engine --output state/recommendations.json recommend
```

Use `rank --kind emerging_actor` for performers with two to four rated, non-cameo titles. Use `--year 2025` for a yearly view and `--weights 0.5 0.2 0.15 0.1 0.05` to check rank sensitivity without changing stored weights. `rank` and `recommend` print counts by default. Use `--output` to save private results. `--dry-run` stages database changes in a temporary copy and skips remote writes.

Film affinity measures your ratings of the films in which a person appears. Billing and character information are estimates of narrative prominence. IMDb principals cover selected credits. The coverage report identifies this limitation.

- [Setup and deployment](docs/setup.md)
- [Architecture and scoring](docs/architecture.md)
- [SQLite schema](docs/schema.md)
- [Operations and recovery](docs/runbook.md)

Data provided by IMDb under its [noncommercial terms](https://developer.imdb.com/non-commercial-datasets/). This product uses the TMDB API but is not endorsed or certified by TMDB. Availability data from JustWatch via TMDB. Provider availability is regional and may change. [TMDB attribution requirements](https://developer.themoviedb.org/docs/faq)

## Workflow templates

The scheduled workflow templates are in `examples/github-workflows/`. Copy them into `.github/workflows/` in your private deployment repository and follow the setup guide to configure your private collection.
