"""Letterboxd snapshots and RSS events."""
import csv
import io
import re
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import PurePosixPath
from urllib.parse import urlsplit

try:
    from defusedxml.ElementTree import fromstring
except ImportError:
    from xml.etree.ElementTree import fromstring as _parse_xml

    def fromstring(body):
        if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
            raise ValueError("RSS document contains a prohibited declaration")
        return _parse_xml(body)

from .database import checkpoint, digest, encode, file_digest

FILES = {
    "diary.csv", "reviews.csv", "ratings.csv", "watched.csv",
    "watchlist.csv", "films.csv", "likes/films.csv",
}
NS = {"lb": "https://letterboxd.com", "tmdb": "https://themoviedb.org"}


def normalize(title):
    title = unicodedata.normalize("NFKD", title.casefold())
    title = "".join(char for char in title if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", title, re.UNICODE))


def canonical(uri):
    parts = urlsplit((uri or "").strip())
    host = (parts.hostname or "").lower()
    paths = parts.path.strip("/").split("/")
    if host in {"letterboxd.com", "www.letterboxd.com"}:
        if paths[0] == "film" and len(paths) >= 2:
            return f"https://letterboxd.com/film/{paths[1]}/"
        if len(paths) >= 3 and paths[1] == "film":
            return f"https://letterboxd.com/film/{paths[2]}/"
    if host == "boxd.it" and len(paths) == 1 and paths[0]:
        return f"https://boxd.it/{paths[0]}"
    return None


def film(db, title, year=None, uri=None, tmdb=None):
    uri = canonical(uri)
    year = int(year) if str(year or "").isdigit() else None
    if not title or not title.strip():
        raise ValueError("Film title is required")
    identity = normalize(title)
    row = db.execute("SELECT film_id FROM film_uris WHERE uri=?", (uri,)).fetchone()
    if row is None and tmdb:
        rows = db.execute("SELECT id FROM films WHERE tmdb_id=?", (tmdb,)).fetchall()
        if len(rows) == 1:
            row = rows[0]
    if row is None and year is not None:
        rows = db.execute(
            """SELECT id FROM films WHERE normalized=? AND year=?
               AND (uri IS NULL OR ? IS NULL OR uri NOT LIKE 'https://letterboxd.com/film/%'
               OR ? NOT LIKE 'https://letterboxd.com/film/%')""", (identity, year, uri, uri)
        ).fetchall()
        if len(rows) == 1:
            row = rows[0]
    if row is None:
        key = db.execute("INSERT INTO films(uri,title,year,normalized,tmdb_id) VALUES (?,?,?,?,?)",
                         (uri, title, year, identity, tmdb)).lastrowid
    else:
        key = row[0]
        db.execute("""UPDATE films SET tmdb_id=coalesce(tmdb_id,?), year=coalesce(year,?),
                   uri=CASE WHEN uri IS NULL OR ? LIKE 'https://letterboxd.com/film/%' THEN coalesce(?,uri)
                   ELSE uri END WHERE id=?""", (tmdb, year, uri, uri, key))
    if uri:
        db.execute("INSERT OR IGNORE INTO film_uris VALUES (?,?)", (uri, key))
    return key


def rating_value(value):
    value = str(value or "").strip().rstrip("+")
    try:
        rating = float(value)
    except ValueError:
        return None
    return rating if rating in {i / 2 for i in range(1, 11)} else None


def has_plus(rating, review):
    markers = re.findall(r"(?<![\w.])([0-5](?:\.5|\.0)?)\s*\+(?!\w)", review or "")
    return any(float(marker) == rating for marker in markers)


def adjusted(rating, review, plus):
    if rating is None:
        return None
    return min(5, rating + plus) if has_plus(rating, review) else rating


def save_rating(db, key, rating, when, source, review, plus):
    if rating is None:
        return
    db.execute("""INSERT INTO personal_ratings(film_id,rating,preference,rated_at,source,plus_marker)
        VALUES (?,?,?,?,?,?) ON CONFLICT(film_id) DO UPDATE SET rating=excluded.rating,
        preference=excluded.preference,rated_at=excluded.rated_at,source=excluded.source,plus_marker=excluded.plus_marker
        WHERE coalesce(excluded.rated_at,'') >= coalesce(personal_ratings.rated_at,'')
           OR (excluded.source='rss' AND personal_ratings.source='rss'
               AND excluded.rated_at=personal_ratings.rated_at)""",
        (key, rating, adjusted(rating, review, plus), when, source, int(has_plus(rating, review))))


def save_entry(db, key, entry, source, occurrence=1):
    day = entry.get("watched") or None
    published = entry.get("published") or None
    guid = entry.get("guid")
    hashed = digest(encode(entry).encode())
    row = db.execute("SELECT id,content_hash FROM diary_entries WHERE guid=?", (guid,)).fetchone()
    if row and row["content_hash"] == hashed:
        return row["id"], False
    identity = f"rss:{guid}" if guid else f"snapshot:{key}:{day or published}:{occurrence}"
    if not row:
        row = db.execute("SELECT id,content_hash FROM diary_entries WHERE identity=?", (identity,)).fetchone()
    if not row and day:
        alternatives = db.execute("""SELECT id,content_hash FROM diary_entries WHERE film_id=?
                AND watched_on=? AND source<>? ORDER BY id""", (key, day, source)).fetchall()
        if len(alternatives) == 1 and occurrence == 1:
            row = alternatives[0]
    values = (key, guid, hashed, day, published, entry.get("rating"), entry.get("rewatch"), entry.get("tags"), source)
    if row:
        entry_id = row["id"]
        db.execute("""UPDATE diary_entries SET film_id=?,guid=coalesce(?,guid),content_hash=?,
            watched_on=?,published_at=?,rating=?,rewatch=?,tags=coalesce(?,tags),source=?,active=1 WHERE id=?""",
            (*values, entry_id))
    else:
        entry_id = db.execute("""INSERT INTO diary_entries(film_id,guid,content_hash,watched_on,
             published_at,rating,rewatch,tags,source,identity) VALUES (?,?,?,?,?,?,?,?,?,?)""",
             (*values, identity)).lastrowid
    if entry.get("review"):
        db.execute("INSERT OR REPLACE INTO reviews VALUES (?,?)", (entry_id, entry["review"]))
    elif source == "rss":
        db.execute("DELETE FROM reviews WHERE entry_id=?", (entry_id,))
    return entry_id, True


def archive_rows(path):
    with zipfile.ZipFile(path) as archive:
        result = {}
        for member in archive.infolist():
            parts = PurePosixPath(member.filename.lower()).parts
            if not parts:
                continue
            name = "/".join(parts[-2:]) if parts[-2:] == ("likes", "films.csv") else parts[-1]
            if name not in FILES:
                continue
            if name in result or member.file_size > 64 * 1024 * 1024:
                raise ValueError("Duplicate or oversized Letterboxd CSV")
            with archive.open(member) as binary:
                reader = csv.DictReader(io.TextIOWrapper(binary, encoding="utf-8-sig", newline=""))
                if not {"Name", "Letterboxd URI"}.issubset(reader.fieldnames or ()):
                    raise ValueError(f"Missing expected columns in {name}")
                result[name] = list(reader)
        if not result:
            raise ValueError("Archive contains no supported Letterboxd CSV")
        return result


def import_tables(db, tables, plus, authoritative=False, sequence=None):
    counts = Counter()
    review_by_key = {}
    seen_diary = Counter()
    seen_ratings = set()
    seen_entries = set()
    seen_watched = set()
    for name in ("watched.csv", "films.csv", "diary.csv", "reviews.csv", "ratings.csv",
                 "watchlist.csv", "likes/films.csv"):
        if name not in tables:
            continue
        if authoritative and name in {"watchlist.csv", "likes/films.csv"}:
            table = "watchlist" if name == "watchlist.csv" else "liked_films"
            db.execute(f"DELETE FROM {table}")
        occurrences = Counter()
        for record in tables[name]:
            title = record.get("Name")
            if not title:
                continue
            key = film(db, title, record.get("Year"), record.get("Letterboxd URI"))
            date = record.get("Date") or None
            day = record.get("Watched Date") or None
            rating = rating_value(record.get("Rating"))
            body = record.get("Review") or ""
            if name in {"watched.csv", "films.csv", "diary.csv", "reviews.csv", "ratings.csv"}:
                db.execute("UPDATE films SET watched=1 WHERE id=?", (key,))
                seen_watched.add(key)
            if name in {"diary.csv", "reviews.csv"}:
                signature = (key, day or date)
                occurrences[signature] += 1
                entry = {"watched": day, "published": date, "rating": rating,
                         "rewatch": int(str(record.get("Rewatch", "")).lower() == "yes"),
                         "tags": record.get("Tags"), "review": body}
                occurrence = occurrences[signature]
                if name == "reviews.csv" and seen_diary[signature]:
                    candidates = db.execute("""SELECT d.id FROM diary_entries d
                       LEFT JOIN reviews r ON r.entry_id=d.id WHERE d.film_id=?
                       AND (d.watched_on=? OR (d.watched_on IS NULL AND d.published_at=?))
                       AND d.rating IS ? AND (r.body IS NULL OR r.body=?) ORDER BY d.id""",
                       (key, day, date, rating, body)).fetchall()
                    if len(candidates) == 1 and body:
                        db.execute("INSERT OR REPLACE INTO reviews VALUES (?,?)", (candidates[0][0], body))
                        seen_entries.add(candidates[0][0])
                    else:
                        seen_entries.add(save_entry(db, key, entry, "snapshot", occurrence)[0])
                else:
                    seen_entries.add(save_entry(db, key, entry, "snapshot", occurrence)[0])
                if name == "diary.csv":
                    seen_diary[signature] += 1
                if body:
                    review_by_key[(key, rating)] = body
            if name == "ratings.csv" and rating is not None:
                seen_ratings.add(key)
            if name in {"diary.csv", "reviews.csv", "ratings.csv"}:
                save_rating(db, key, rating, date or day, "snapshot",
                            body or review_by_key.get((key, rating)), plus)
            if name in {"watchlist.csv", "likes/films.csv"}:
                table = "watchlist" if name == "watchlist.csv" else "liked_films"
                db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?,?)", (key, date))
            counts[name] += 1
    if authoritative and sequence:
        cutoff = sequence[:10]
        if "watched.csv" in tables:
            obsolete_watched = [(row[0],) for row in db.execute("""SELECT f.id FROM films f WHERE f.watched=1
                AND NOT EXISTS (SELECT 1 FROM diary_entries d WHERE d.film_id=f.id AND d.active=1
                AND d.source='rss' AND coalesce(substr(d.published_at,1,10),d.watched_on,'')>?)""", (cutoff,))
                if row[0] not in seen_watched]
            db.executemany("UPDATE films SET watched=0 WHERE id=?", obsolete_watched)
        if "ratings.csv" in tables:
            obsolete = [(row[0],) for row in db.execute(
                "SELECT film_id FROM personal_ratings WHERE coalesce(rated_at,'')<=?", (cutoff,)
            ) if row[0] not in seen_ratings]
            db.executemany("DELETE FROM personal_ratings WHERE film_id=?", obsolete)
        if "diary.csv" in tables and "reviews.csv" in tables:
            obsolete = [(row[0],) for row in db.execute(
                """SELECT id FROM diary_entries WHERE active=1 AND
                   coalesce(substr(published_at,1,10),watched_on,'')<=?""", (cutoff,)
            ) if row[0] not in seen_entries]
            db.executemany("UPDATE diary_entries SET active=0 WHERE id=?", obsolete)
    return dict(counts)


def import_zip(db, path, plus, sequence=None):
    version = file_digest(path)
    if checkpoint(db, f"zip:{version}"):
        return {}
    tables = archive_rows(path)
    authoritative = not sequence or sequence >= (checkpoint(db, "snapshot:latest") or "")
    if not authoritative:
        checkpoint(db, f"zip:{version}", "superseded")
        return {}
    counts = import_tables(db, tables, plus, authoritative=True, sequence=sequence)
    checkpoint(db, f"zip:{version}", encode(counts))
    if sequence:
        checkpoint(db, "snapshot:latest", sequence)
    return counts


def parse_rss(body):
    root = fromstring(body)
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("Response is not a Letterboxd RSS channel")
    for item in root.findall("./channel/item"):
        def get(path):
            return item.findtext(path, namespaces=NS)
        guid = get("guid")
        title = get("lb:filmTitle")
        if not guid or not title:
            continue
        published = get("pubDate")
        tmdb = get("tmdb:movieId")
        rewatch = get("lb:rewatch")
        yield {
            "guid": guid, "title": title, "year": get("lb:filmYear"),
            "uri": canonical(get("link")), "tmdb": int(tmdb) if tmdb and tmdb.isdigit() else None,
            "rating": rating_value(get("lb:memberRating")), "watched": get("lb:watchedDate"),
            "published": parsedate_to_datetime(published).astimezone(timezone.utc).isoformat() if published else None,
            "rewatch": int(rewatch.lower() == "yes") if rewatch else None,
            "review": get("description") if "review" in guid or "/review/" in (get("link") or "") else None,
            "liked": get("lb:memberLike"),
            "tags": ", ".join(node.text for node in item.findall("category") if node.text) or None,
        }


def ingest_rss(db, body, plus):
    changed = 0
    for entry in sorted(parse_rss(body), key=lambda row: row["published"] or ""):
        key = film(db, entry["title"], entry["year"], entry["uri"], entry["tmdb"])
        _, updated = save_entry(db, key, entry, "rss")
        db.execute("UPDATE films SET watched=1 WHERE id=?", (key,))
        if updated:
            if str(entry.get("liked") or "").lower() == "yes":
                db.execute("INSERT OR IGNORE INTO liked_films VALUES (?,?)", (key, entry["watched"]))
            save_rating(db, key, entry["rating"], entry["published"] or entry["watched"], "rss", entry["review"], plus)
            changed += 1
    checkpoint(db, "rss:checked", datetime.now(timezone.utc).isoformat())
    return changed
