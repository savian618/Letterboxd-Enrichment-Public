"""Consolidate the observed Google Sheets layouts without mutating either source."""
import re
from datetime import datetime

from .database import digest, encode
from .enrichment import ROLE_TIERS, credit, integer, person, put_metadata
from .ingestion import film, import_tables, normalize

HISTORY = {"Watched": "watched.csv", "Ratings": "ratings.csv", "Diary": "diary.csv",
           "Reviews": "reviews.csv", "Watchlist": "watchlist.csv", "Liked Films": "likes/films.csv"}


def rows(grid):
    if grid:
        header, *data = grid
        for row in data:
            if any(cell not in ("", None) for cell in row):
                yield dict(zip(header, row))


def iso_date(value):
    value = str(value or "").strip()
    for pattern in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            pass
    return None


def split_list(value):
    return [part.strip() for part in re.split(r"[,;]", str(value or "")) if part.strip()] or None


def override(db, key, person_id, field, value, source, date=None, confidence=None, method=None):
    db.execute("""INSERT INTO manual_overrides(film_id,person_id,field,value,source,verified_at,confidence,method)
        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(film_id,person_id,field) DO UPDATE SET value=excluded.value,
        source=excluded.source,verified_at=excluded.verified_at,confidence=excluded.confidence,method=excluded.method
        WHERE manual_overrides.source <> 'manual' OR excluded.source='manual'""",
        (key, person_id, field, str(value), source, date, confidence, method))


def import_legacy(db, book, tabs, plus, history=True):
    counts = {}
    for tab, grid in tabs.items():
        records = list(rows(grid))
        counts[tab] = len(records)
        for row in records:
            payload = encode(row)
            db.execute("INSERT OR IGNORE INTO legacy_rows VALUES (?,?,?,?)",
                       (book, tab, digest(payload.encode()), payload))
    if history:
        tables = {}
        for tab, filename in HISTORY.items():
            if tab in tabs:
                tables[filename] = [
                    {**record, "Date": iso_date(record.get("Date")), "Watched Date": iso_date(record.get("Watched Date"))}
                    for record in rows(tabs[tab])]
        import_tables(db, tables, plus)
    keys = {}
    for row in rows(tabs.get("Movies")):
        if not row.get("Title"):
            continue
        key = film(db, str(row["Title"]), row.get("Year"), row.get("Letterboxd URI"), integer(row.get("TMDb ID")))
        keys[str(row.get("Movie Key"))] = key
        verified = iso_date(row.get("Verified Date"))
        imdb_id = str(row.get("IMDb ID") or "").strip()
        prior = db.execute("SELECT imdb_id,verified_at FROM films WHERE id=?", (key,)).fetchone()
        if re.fullmatch(r"tt\d+", imdb_id):
            if prior["verified_at"] and prior["imdb_id"] != imdb_id:
                db.execute("INSERT OR IGNORE INTO match_candidates VALUES (?,?,'legacy conflict',0.95)", (key, imdb_id))
            else:
                db.execute("""UPDATE films SET imdb_id=?,match_method='legacy mapping',
                    confidence=?,verified_at=coalesce(?,verified_at) WHERE id=?""",
                    (imdb_id, 1 if verified else 0.9, verified, key))
                if verified:
                    override(db, key, "", "imdb_id", imdb_id, "legacy", verified)
        previous = db.execute("SELECT payload FROM metadata_sources WHERE film_id=? AND source='legacy'", (key,)).fetchone()
        import json
        metadata = json.loads(previous[0]) if previous else {}
        values = {
            "genres": split_list(row.get("Genres")), "countries": split_list(row.get("Production Countries")),
            "language": row.get("Original Language") or None, "runtime": integer(row.get("Runtime (min)")),
            "source_material": row.get("Source Material") or None,
        }
        for field, value in values.items():
            if value and (verified or not metadata.get(field)):
                metadata[field] = value
        if metadata:
            put_metadata(db, key, "legacy", metadata)
        for field, role in (("Director(s)", "director"), ("Screenwriter(s)", "writer"),
                            ("Cinematographer", "cinematographer"), ("Composer / Original Music", "composer")):
            for name in split_list(row.get(field)) or ():
                legacy_credit(db, key, name, role)
    for row in rows(tabs.get("Credits")):
        name = str(row.get("Person") or "").strip()
        if not name:
            continue
        key = keys.get(str(row.get("Movie Key")))
        if key is None and row.get("Title"):
            key = film(db, str(row["Title"]), row.get("Year"))
        if key is None:
            continue
        tier = str(row.get("Narrative Role Tier") or "").lower().strip()
        if "co-lead" in tier or "lead" in tier:
            tier = "lead"
        if tier == "minor role":
            tier = "minor"
        role = "cast"
        function = str(row.get("Character / Function") or "").strip()
        if function.lower() in {"director", "writer", "cinematographer", "composer", "screenwriter"}:
            role = "writer" if function.lower() == "screenwriter" else function.lower()
        identity = legacy_credit(db, key, name, role, integer(row.get("Source List Position")), function)
        verified = iso_date(row.get("Verified Date"))
        label = str(row.get("Tier Confidence") or "").lower()
        confidence = 0.85 if label.startswith("high") else 0.4 if label.startswith("low") else 0.65
        method = "Registry editorial classification" if "editorial" in label else "Registry role classification"
        if role == "cast" and tier in ROLE_TIERS:
            override(db, key, identity, "role", tier, "legacy", verified, confidence, method)
        if role == "cast" and row.get("Role Weight") not in (None, ""):
            try:
                weight = float(row["Role Weight"])
            except (TypeError, ValueError):
                continue
            if 0 <= weight <= 1:
                override(db, key, identity, "role_weight", weight, "legacy", verified, confidence, method)
    return counts


def legacy_credit(db, key, name, role, billing=None, character=None):
    identity = f"legacy:{normalize(name)}"
    person(db, identity, name)
    credit(db, key, identity, role, "legacy", billing, character)
    return identity
