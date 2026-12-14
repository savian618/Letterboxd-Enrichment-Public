"""Stream public IMDb datasets and enrich selected titles."""
import csv
import gzip
import json
import re
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from time import monotonic

from .database import encode, file_digest
from .ingestion import normalize
from .matching import Candidates, accepted

BASE = "https://datasets.imdbws.com"
DATASETS = ("title.akas", "title.basics", "title.principals", "title.crew", "name.basics", "title.ratings")
ROLE_TIERS = {"lead": 1, "major supporting": 0.75, "supporting": 0.5, "minor": 0.25, "cameo": 0}
CAST = {"actor", "actress", "cast"}


def integer(value):
    return int(value) if str(value or "").isdigit() else None


def split(value):
    return value.split(",") if value and value != r"\N" else None


def estimate(billing, source, character=None):
    if character and re.search(r"\bcameo\b", character, re.I):
        return "cameo", "character label", 0.65
    if billing is None:
        return None, None, None
    ordinal = billing + 1 if source == "tmdb" else billing
    tier = "lead" if ordinal <= 2 else "major supporting" if ordinal <= 4 else "supporting" if ordinal <= 8 else "minor"
    return tier, f"{source} billing proxy", 0.45 if source == "imdb" else 0.55


def person(db, key, name=None, imdb_id=None, tmdb_id=None):
    db.execute("""INSERT INTO people VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET
             name=coalesce(excluded.name,people.name),imdb_id=coalesce(excluded.imdb_id,people.imdb_id),
             tmdb_id=coalesce(excluded.tmdb_id,people.tmdb_id)""", (key, name, imdb_id, tmdb_id))


def credit(db, film_id, person_id, role, source, billing=None, characters=None):
    tier, method, confidence = estimate(billing, source, characters) if role in CAST else (None, None, None)
    db.execute("INSERT OR REPLACE INTO film_credits VALUES (?,?,?,?,?,?,?,?,?)",
               (film_id, person_id, role, source, billing, characters, tier, method, confidence))


def put_metadata(db, key, source, payload):
    db.execute("""INSERT OR REPLACE INTO metadata_sources(film_id,source,payload) VALUES (?,?,?)""",
               (key, source, encode(payload)))
    merged = {}
    for row in db.execute("""SELECT payload FROM metadata_sources WHERE film_id=?
            ORDER BY CASE source WHEN 'legacy' THEN 3 WHEN 'imdb' THEN 2 ELSE 1 END""", (key,)):
        values = json.loads(row[0])
        merged.update({name: val for name, val in values.items() if val is not None})
        for name, val in values.items():
            merged.setdefault(name, val)
    db.execute("UPDATE films SET metadata=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (encode(merged), key))


@contextmanager
def dataset(http, db, name, local, metrics, retained=None):
    filename = f"{name}.tsv.gz"
    started = monotonic()
    with tempfile.TemporaryDirectory() as temporary:
        if local:
            path = Path(local) / filename
            version = file_digest(path)
        else:
            path = retained or Path(temporary) / filename
            with http.stream("GET", f"{BASE}/{filename}") as response:
                response.raise_for_status()
                version = response.headers.get("etag") or response.headers.get("last-modified")
                with path.open("wb") as output:
                    for block in response.iter_raw():
                        output.write(block)
            version = version or file_digest(path)
        size = path.stat().st_size
        with gzip.open(path, "rt", encoding="utf-8", newline="") as stream:
            yield csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
        db.execute("INSERT OR REPLACE INTO dataset_versions(dataset,version,bytes) VALUES (?,?,?)",
                   (name, version, size))
        metrics[name] = {"bytes": size, "seconds": round(monotonic() - started, 2)}


def refresh_imdb(db, http, local=None, film_ids=None):
    """Filter streams and retain collection-relevant rows."""
    with tempfile.TemporaryDirectory() as scratch:
        return _refresh_imdb(db, http, local, Path(scratch) / "title.akas.tsv.gz", film_ids)


def _refresh_imdb(db, http, local, aka_copy, film_ids):
    films = [row for row in db.execute("SELECT * FROM films") if film_ids is None or row["id"] in film_ids]
    if not films:
        return {}
    metrics = {}
    aliases = defaultdict(set)
    matcher = Candidates([row for row in films if not row["verified_at"] and row["match_method"] != "tmdb"])
    known = {row["imdb_id"] for row in films if row["imdb_id"]}
    with dataset(http, db, "title.akas", local, metrics, retained=aka_copy) as rows:
        for row in rows:
            title = row["title"]
            if row["titleId"] in known or (len(title) <= 250 and normalize(title) in matcher.exact):
                aliases[row["titleId"]].add(title)
    metadata = {}
    with dataset(http, db, "title.basics", local, metrics) as rows:
        for row in rows:
            key = row["tconst"]
            if row["titleType"] in {"tvEpisode", "videoGame", "tvSeries", "tvSeason"} and key not in known:
                continue
            year = integer(row["startYear"])
            matcher.add(key, row["primaryTitle"], year, "primary title", include_fuzzy=True)
            matcher.add(key, row["originalTitle"], year, "original title", include_fuzzy=True)
            for alias in aliases.get(key, ()):
                matcher.add(key, alias, year, "alternate title")
            if key in known or key in aliases or any(
                normalize(row[field]) in matcher.exact for field in ("primaryTitle", "originalTitle")
            ):
                metadata[key] = {
                    "imdb_title": row["primaryTitle"], "original_title": row["originalTitle"],
                    "imdb_year": year, "runtime": integer(row["runtimeMinutes"]),
                    "genres": split(row["genres"]), "alternate_titles": sorted(aliases.get(key, ())) or None,
                }
    selected = defaultdict(list)
    for row in films:
        key = row["id"]
        imdb_id = row["imdb_id"]
        if not row["verified_at"] and row["match_method"] != "tmdb":
            ranked = matcher.ranked(key)
            db.execute("DELETE FROM match_candidates WHERE film_id=?", (key,))
            db.executemany("INSERT INTO match_candidates VALUES (?,?,?,?)",
                           ((key, candidate, method, score) for candidate, method, score in ranked))
            if accepted(ranked):
                imdb_id, method, score = ranked[0]
                db.execute("UPDATE films SET imdb_id=?,match_method=?,confidence=? WHERE id=?",
                           (imdb_id, method, score, key))
            elif ranked or imdb_id is None:
                imdb_id = None
                db.execute("UPDATE films SET imdb_id=NULL,match_method=NULL,confidence=NULL,cast_coverage=NULL WHERE id=?", (key,))
                db.execute("DELETE FROM film_credits WHERE film_id=? AND source='imdb'", (key,))
                db.execute("DELETE FROM external_ratings WHERE film_id=? AND source='imdb'", (key,))
                db.execute("DELETE FROM metadata_sources WHERE film_id=? AND source='imdb'", (key,))
                sources = db.execute("SELECT source,payload FROM metadata_sources WHERE film_id=? LIMIT 1", (key,)).fetchone()
                if sources:
                    put_metadata(db, key, sources[0], json.loads(sources[1]))
                else:
                    db.execute("UPDATE films SET metadata='{}' WHERE id=?", (key,))
        if imdb_id:
            selected[imdb_id].append(key)
            if imdb_id in metadata:
                put_metadata(db, key, "imdb", metadata[imdb_id])
    alias_start = monotonic()
    full_aliases = defaultdict(set)
    alias_path = Path(local) / "title.akas.tsv.gz" if local else aka_copy
    if selected and matcher.films:
        with gzip.open(alias_path, "rt", encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE):
                if row["titleId"] in selected and row["title"] != r"\N":
                    full_aliases[row["titleId"]].add(row["title"])
        for imdb_id, titles in full_aliases.items():
            if imdb_id in metadata:
                metadata[imdb_id]["alternate_titles"] = sorted(titles)
                for key in selected[imdb_id]:
                    put_metadata(db, key, "imdb", metadata[imdb_id])
    if not local:
        aka_copy.unlink()
    metrics["title.akas"]["alias_resolution_seconds"] = round(monotonic() - alias_start, 2)
    names = set()
    principal_cast = set()
    principal_positions = defaultdict(int)
    with dataset(http, db, "title.principals", local, metrics) as rows:
        for row in rows:
            keys = selected.get(row["tconst"])
            if not keys:
                continue
            role = row["category"]
            if role not in CAST | {"director", "writer", "cinematographer", "composer"}:
                continue
            name_id = row["nconst"]
            names.add(name_id)
            person(db, name_id, imdb_id=name_id)
            if role in CAST:
                principal_positions[row["tconst"]] += 1
            for key in keys:
                if role in CAST:
                    principal_cast.add(key)
                credit(db, key, name_id, role, "imdb",
                       principal_positions[row["tconst"]] if role in CAST else integer(row["ordering"]),
                       row["characters"] if row["characters"] != r"\N" else None)
    with dataset(http, db, "title.crew", local, metrics) as rows:
        for row in rows:
            keys = selected.get(row["tconst"])
            if not keys:
                continue
            for field, role in (("directors", "director"), ("writers", "writer")):
                for name_id in split(row[field]) or ():
                    names.add(name_id)
                    person(db, name_id, imdb_id=name_id)
                    for key in keys:
                        db.execute("INSERT OR IGNORE INTO film_credits(film_id,person_id,role,source) VALUES (?,?,?,?)",
                                   (key, name_id, role, "imdb"))
    with dataset(http, db, "name.basics", local, metrics) as rows:
        for row in rows:
            if row["nconst"] in names:
                person(db, row["nconst"], row["primaryName"], imdb_id=row["nconst"])
    with dataset(http, db, "title.ratings", local, metrics) as rows:
        for row in rows:
            for key in selected.get(row["tconst"], ()):
                db.execute("""INSERT OR REPLACE INTO external_ratings(film_id,source,rating,votes)
                    VALUES (?,'imdb',?,?)""", (key, float(row["averageRating"]), integer(row["numVotes"])))
    db.executemany("""UPDATE films SET cast_coverage=coalesce(cast_coverage,'IMDb principals only') WHERE id=?""",
                   ((key,) for key in principal_cast))
    return metrics
