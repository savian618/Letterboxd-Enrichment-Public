"""Supplement IMDb with TMDB metadata and region-aware JustWatch availability."""
from datetime import datetime, timedelta, timezone

from .database import checkpoint
from .enrichment import credit, integer, person, put_metadata
from .ingestion import normalize

BASE = "https://api.themoviedb.org/3"
JOBS = {"Director": "director", "Writer": "writer", "Screenplay": "writer",
        "Director of Photography": "cinematographer", "Original Music Composer": "composer"}


def get(http, token, path, **parameters):
    response = http.get(BASE + path, params=parameters, headers={"Authorization": f"Bearer {token}"})
    response.raise_for_status()
    return response.json()


def identify(http, token, film):
    if film["tmdb_id"]:
        return "movie", film["tmdb_id"]
    if film["imdb_id"]:
        found = get(http, token, f"/find/{film['imdb_id']}", external_source="imdb_id")
        matches = [(media, item["id"]) for media in ("movie", "tv") for item in found.get(f"{media}_results", [])]
        return matches[0] if len(matches) == 1 else None
    found = get(http, token, "/search/movie", query=film["title"], year=film["year"] or "").get("results", [])
    matches = [item for item in found if film["year"] and
               integer(item.get("release_date", "")[:4]) == film["year"] and
               normalize(film["title"]) in {normalize(item["title"]), normalize(item["original_title"])}]
    return ("movie", matches[0]["id"]) if len(matches) == 1 else None


def enrich(db, http, token, region, refresh=False, limit=None):
    if not token:
        return {"updated": 0, "unresolved": 0, "failed": 0, "enabled": False}
    now = datetime.now(timezone.utc)
    counts = {"updated": 0, "unresolved": 0, "failed": 0, "enabled": True}
    import httpx
    attempted = 0
    for film in list(db.execute("""SELECT f.* FROM films f LEFT JOIN watchlist w ON f.id=w.film_id
            ORDER BY (f.watched=1 AND coalesce(f.cast_coverage,'')<>'TMDB listed cast') DESC,
                     (f.watched=1) DESC, (f.tmdb_id IS NOT NULL) DESC, (w.film_id IS NOT NULL) DESC, f.id DESC""")):
        key = film["id"]
        check = f"tmdb:{region}:{key}"
        previous = checkpoint(db, check)
        if not refresh and previous and datetime.fromisoformat(previous) > now - timedelta(days=14):
            continue
        if limit is not None and attempted >= limit:
            break
        attempted += 1
        try:
            match = identify(http, token, film)
            if match is None:
                counts["unresolved"] += 1
                checkpoint(db, check, now.isoformat())
                continue
            media, tmdb_id = match
            cast_endpoint = "credits" if media == "movie" else "aggregate_credits"
            data = get(http, token, f"/{media}/{tmdb_id}",
                       append_to_response=f"{cast_endpoint},external_ids,keywords,watch/providers")
        except httpx.HTTPStatusError as failure:
            if failure.response.status_code in {401, 403}:
                raise
            if failure.response.status_code == 404:
                counts["unresolved"] += 1
                checkpoint(db, check, now.isoformat())
                continue
            counts["failed"] += 1
            continue
        except (httpx.RequestError, ValueError):
            counts["failed"] += 1
            continue
        imdb_id = data.get("imdb_id") or data.get("external_ids", {}).get("imdb_id")
        if film["imdb_id"] and imdb_id and imdb_id != film["imdb_id"]:
            db.execute("INSERT OR IGNORE INTO match_candidates VALUES (?,?,'TMDB conflict',0.95)", (key, imdb_id))
            counts["unresolved"] += 1
            checkpoint(db, check, now.isoformat())
            continue
        db.execute("""UPDATE films SET tmdb_id=?,imdb_id=coalesce(imdb_id,?),
            match_method=CASE WHEN ? IS NOT NULL AND verified_at IS NULL THEN 'tmdb' ELSE match_method END,
            confidence=CASE WHEN ? IS NOT NULL AND verified_at IS NULL THEN 0.98 ELSE confidence END WHERE id=?""",
            (tmdb_id if media == "movie" else None, imdb_id, imdb_id, imdb_id, key))
        poster = data.get("poster_path")
        put_metadata(db, key, "tmdb", {
            "runtime": data.get("runtime") or None, "original_title": data.get("original_title") or data.get("original_name"),
            "tmdb_media_type": media, "tmdb_external_media_id": tmdb_id,
            "genres": [item["name"] for item in data.get("genres", [])] or None,
            "countries": [item["iso_3166_1"] for item in data.get("production_countries", [])] or None,
            "language": data.get("original_language"), "plot": data.get("overview") or None,
            "keywords": [item["name"] for item in data.get("keywords", {}).get("keywords", [])] or None,
            "poster": f"https://image.tmdb.org/t/p/w500{poster}" if poster else None,
        })
        if data.get("vote_count"):
            db.execute("""INSERT OR REPLACE INTO external_ratings(film_id,source,rating,votes)
                VALUES (?,'tmdb',?,?)""", (key, data.get("vote_average"), data["vote_count"]))
        credits = data.get(cast_endpoint) or {}
        cast = credits.get("cast", [])
        if media == "tv":
            cast = [dict(item, order=item.get("order", index),
                         character=" / ".join(role["character"] for role in item.get("roles", [])
                                              if role.get("character")))
                    for index, item in enumerate(cast)]
        if cast:
            db.execute("DELETE FROM film_credits WHERE film_id=? AND source='tmdb' AND role='cast'", (key,))
            db.execute("UPDATE films SET cast_coverage='TMDB listed cast' WHERE id=?", (key,))
        for entry, role in [(item, "cast") for item in cast] + [
            (item, JOBS[item["job"]]) for item in credits.get("crew", []) if item.get("job") in JOBS
        ]:
            existing = db.execute("""SELECT DISTINCT p.id FROM people p JOIN film_credits c ON c.person_id=p.id
                WHERE c.film_id=? AND p.name=? COLLATE NOCASE AND p.imdb_id IS NOT NULL""",
                (key, entry["name"])).fetchall()
            mapped = db.execute("SELECT id,imdb_id FROM people WHERE tmdb_id=? ORDER BY imdb_id DESC LIMIT 1", (entry["id"],)).fetchone()
            person_id = (mapped[0] if mapped and mapped["imdb_id"] else existing[0][0] if len(existing) == 1
                         else mapped[0] if mapped else f"tmdb:{entry['id']}")
            person(db, person_id, entry["name"], tmdb_id=entry["id"])
            credit(db, key, person_id, role, "tmdb", entry.get("order"), entry.get("character") or None)
        providers = data.get("watch/providers", {}).get("results")
        if providers is not None:
            db.execute("DELETE FROM streaming_availability WHERE film_id=? AND region=?", (key, region))
            listing = providers.get(region, {})
            for kind in ("flatrate", "rent", "buy", "free", "ads"):
                for provider in listing.get(kind, []):
                    db.execute("""INSERT OR REPLACE INTO streaming_availability(film_id,region,provider,kind,url)
                        VALUES (?,?,?,?,?)""", (key, region, provider["provider_name"], kind, listing.get("link")))
        checkpoint(db, check, now.isoformat())
        counts["updated"] += 1
    return counts
