"""Distinct-film affinity, cohort reports, and evidence coverage."""
import json
import math
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from statistics import mean, pstdev

from .actors import performer_boards, weighted_score
from .database import encode
from .enrichment import CAST, ROLE_TIERS
from .ingestion import adjusted, normalize

TABLES = {"actor": "actor_statistics", "director": "director_statistics", "genre": "genre_statistics"}


def collection(db):
    films = {}
    for row in db.execute("""SELECT f.*,r.rating,r.preference,r.rated_at,
        EXISTS(SELECT 1 FROM liked_films l WHERE l.film_id=f.id) liked,
        EXISTS(SELECT 1 FROM watchlist w WHERE w.film_id=f.id) watchlisted
        FROM films f LEFT JOIN personal_ratings r ON r.film_id=f.id"""):
        item = dict(row)
        item["metadata"] = json.loads(item["metadata"])
        item["viewings"] = []
        item["reviews"] = []
        item["external"] = {}
        item["credits"] = {}
        films[item["id"]] = item
    for row in db.execute("""SELECT d.*,r.body FROM diary_entries d LEFT JOIN reviews r ON r.entry_id=d.id
        WHERE d.active=1 AND d.watched_on IS NOT NULL"""):
        films[row["film_id"]]["viewings"].append(dict(row))
    for row in db.execute("SELECT d.film_id,r.body FROM reviews r JOIN diary_entries d ON d.id=r.entry_id WHERE d.active=1"):
        films[row["film_id"]]["reviews"].append(row["body"])
    for row in db.execute("SELECT * FROM external_ratings WHERE rating IS NOT NULL"):
        films[row["film_id"]]["external"][row["source"]] = row["rating"] / 2
    overrides = {}
    for row in db.execute("SELECT * FROM manual_overrides WHERE field IN ('role','role_weight')"):
        overrides[(row["film_id"], row["person_id"], row["field"])] = row
    tmdb_identity = {}
    for row in db.execute("""SELECT tmdb_id, min(id) AS id FROM people WHERE tmdb_id IS NOT NULL
            AND imdb_id IS NOT NULL GROUP BY tmdb_id HAVING count(*)=1"""):
        tmdb_identity[row["tmdb_id"]] = row["id"]
    credits = list(db.execute("""SELECT c.*,p.name,p.imdb_id,p.tmdb_id
        FROM film_credits c JOIN people p ON p.id=c.person_id
        ORDER BY CASE c.source WHEN 'legacy' THEN 3 WHEN 'tmdb' THEN 2 WHEN 'imdb' THEN 1 ELSE 0 END"""))
    provider_names = defaultdict(set)
    for row in credits:
        if row["source"] != "legacy" and row["name"]:
            kind = "actor" if row["role"] in CAST else row["role"]
            provider_names[(row["film_id"], kind, normalize(row["name"]))].add(
                tmdb_identity.get(row["tmdb_id"], row["person_id"]))
    for row in credits:
        key = row["film_id"]
        kind = "actor" if row["role"] in CAST else row["role"]
        source_id = row["person_id"]
        identity = tmdb_identity.get(row["tmdb_id"], source_id)
        if row["source"] == "legacy" and row["name"]:
            matches = provider_names[(key, kind, normalize(row["name"]))]
            if len(matches) == 1:
                identity = next(iter(matches))
        classification = overrides.get((key, identity, "role"), overrides.get((key, source_id, "role")))
        weight_override = overrides.get((key, identity, "role_weight"), overrides.get((key, source_id, "role_weight")))
        evidence = classification if classification and classification["source"] == "manual" else weight_override or classification
        weight = (float(evidence["value"]) if evidence and evidence["field"] == "role_weight" else
                  ROLE_TIERS.get(evidence["value"] if evidence else row["estimated_tier"]) if kind == "actor" else 1)
        confidence = row["confidence"] if kind == "actor" else 1
        if evidence:
            confidence = evidence["confidence"] if evidence["confidence"] is not None else (
                1 if evidence["source"] == "manual" else 0.65)
        existing = films[key]["credits"].get((kind, identity))
        if row["source"] == "legacy" and existing and not classification and weight_override is None:
            continue
        films[key]["credits"][(kind, identity)] = (row["name"], weight, confidence)
    return films


def period_films(films, period, plus):
    for item in films.values():
        if period == "lifetime":
            yield item
            continue
        viewings = [view for view in item["viewings"] if view["watched_on"][:4] == period]
        rated_this_year = str(item["rated_at"] or "")[:4] == period
        if not viewings and not rated_this_year:
            continue
        scoped = dict(item, viewings=viewings, watched=1)
        rated_views = sorted((view for view in viewings if view["rating"] is not None),
                             key=lambda view: (view["watched_on"], view["published_at"] or "", view["id"]))
        if rated_views:
            latest = rated_views[-1]
            scoped["rating"] = latest["rating"]
            scoped["preference"] = adjusted(latest["rating"], latest["body"], plus)
            if scoped["rating"] == item["rating"] and rated_this_year:
                scoped["preference"] = item["preference"]
        elif not rated_this_year:
            scoped["rating"] = scoped["preference"] = None
        yield scoped


def affinity(items, baseline, high_prior, config):
    watched = [(film, weight, confidence) for film, weight, confidence in items if film["watched"] and weight > 0]
    rated = [(film, weight, confidence) for film, weight, confidence in watched if film["rating"] is not None]
    total = sum(weight for _, weight, _ in rated)
    if not total:
        return None
    effective = sum(weight for _, weight, _ in watched)
    prior = config["prior_strength"]
    weighted = sum(film["preference"] * weight for film, weight, _ in rated) / total
    bayesian = (weighted * total + baseline * prior) / (total + prior)
    high = sum(weight for film, weight, _ in rated if film["rating"] >= 4.5)
    variance = sum(weight * (film["preference"] - weighted) ** 2 for film, weight, _ in rated) / total
    dispersion = math.sqrt(variance)
    observed = [(film, weight) for film, weight, _ in watched if film["viewings"]]
    repeated = [(film, weight) for film, weight in observed if len({view["watched_on"] for view in film["viewings"]}) >= 2
                or any(view["rewatch"] for view in film["viewings"])]
    components = [
        bayesian * 20,
        min(100, math.log1p(effective) / math.log1p(config["saturation"]) * 100),
        (high + high_prior * prior) / (total + prior) * 100,
        max(0, bayesian - dispersion) * 20,
        100 * sum(weight for _, weight in repeated) / sum(weight for _, weight in observed) if observed else None,
    ]
    contributions = [(value, weight) for value, weight in zip(components, config["weights"]) if value is not None]
    score = sum(value * weight for value, weight in contributions) / sum(weight for _, weight in contributions)
    ordered = sorted(rated, key=lambda row: (row[0]["preference"], row[0]["title"]))
    known = sum(confidence or 0 for _, _, confidence in watched) / len(watched)
    data = {
        "score": round(score, 4), "watched": len(watched), "rated": len(rated),
        "effective_count": effective, "average": mean(film["rating"] for film, _, _ in rated),
        "adjusted_average": weighted, "bayesian_average": bayesian,
        "five_star": sum(film["rating"] == 5 for film, _, _ in rated),
        "high_count": sum(film["rating"] >= 4.5 for film, _, _ in rated),
        "high_percentage": 100 * high / total, "rating_stddev": dispersion,
        "rewatches": len(repeated), "rewatch_evidence": len(observed),
        "highest": [film["title"] for film, _, _ in reversed(ordered[-5:])],
        "lowest": [film["title"] for film, _, _ in ordered[:5]],
        "watchlist": [film["title"] for film, weight, _ in items if film["watchlisted"] and weight > 0],
        "metadata_coverage": sum(bool(film["cast_coverage"] or film["metadata"]) for film, _, _ in watched) / len(watched),
        "confidence": known * total / (total + prior),
        "components": components,
    }
    for provider in ("imdb", "tmdb"):
        gaps = [film["rating"] - film["external"][provider] for film, _, _ in rated if provider in film["external"]]
        data[f"{provider}_gap"] = mean(gaps) if gaps else None
        data[f"{provider}_gap_count"] = len(gaps)
        data[f"{provider}_gap_stddev"] = pstdev(gaps) if gaps else None
    return data


def rebuild(db, config, as_of=None):
    as_of = as_of or datetime.now(ZoneInfo(config["timezone"])).date()
    plus = config["plus_adjustment"]
    db.execute("UPDATE personal_ratings SET preference=min(5,rating+?*plus_marker) WHERE preference<>min(5,rating+?*plus_marker)", (plus, plus))
    films = collection(db)
    periods = {"lifetime"}
    for item in films.values():
        periods.update(view["watched_on"][:4] for view in item["viewings"])
        if item["rated_at"]:
            periods.add(item["rated_at"][:4])
    for table in (*TABLES.values(), "other_statistics"):
        db.execute(f"DELETE FROM {table}")
    for period in sorted(periods):
        cohort = list(period_films(films, period, plus))
        values = [film["preference"] for film in cohort if film["preference"] is not None]
        baseline = mean(values) if values else 3.5
        high_prior = mean(film["rating"] >= 4.5 for film in cohort if film["rating"] is not None) if values else 0
        groups = defaultdict(lambda: defaultdict(list))
        labels = {}
        for film in cohort:
            for (role, key), (name, weight, confidence) in film["credits"].items():
                if weight is not None and weight > 0:
                    groups[role][key].append((film, weight, confidence))
                    labels[(role, key)] = name or key
            credits = film["credits"]
            directors = [(key, value[0]) for (role, key), value in credits.items() if role == "director"]
            for (role, actor), (name, weight, confidence) in credits.items():
                if role == "actor" and weight:
                    for director, director_name in directors:
                        pair = f"{actor}|{director}"
                        labels[("collaboration", pair)] = f"{name or actor} / {director_name or director}"
                        groups["collaboration"][pair].append((film, weight, confidence))
            metadata = film["metadata"]
            attributes = {
                "genre": metadata.get("genres"), "country": metadata.get("countries"),
                "language": [metadata.get("language")],
                "decade": [f"{film['year'] // 10 * 10}s"] if film["year"] else [],
            }
            for category, terms in attributes.items():
                for term in set(terms or ()) - {None, ""}:
                    groups[category][term].append((film, 1, 1))
        for category, subjects in groups.items():
            results = defaultdict(list)
            for subject, items in subjects.items():
                name = labels.get((category, subject), subject)
                if category == "actor":
                    for board, data in performer_boards(items, name, baseline, high_prior, config, as_of,
                                                        period == "lifetime").items():
                        results[board].append((subject, data))
                    continue
                data = affinity(items, baseline, high_prior, config)
                if data:
                    results[category].append((subject, dict(data, name=name)))
            if category == "actor" and period == "lifetime":
                rows = results["actor"]
                original_order = {subject: rank for rank, (subject, _) in enumerate(
                    sorted(rows, key=lambda item: (-item[1]["original_score"], item[1]["name"], item[0])), 1)}
                no_praise_order = {subject: rank for rank, (subject, _) in enumerate(
                    sorted(rows, key=lambda item: (-item[1]["revised_without_praise"], item[1]["name"], item[0])), 1)}
                for subject, data in rows:
                    data["original_rank_same_credits"] = original_order[subject]
                    data["revised_rank_without_praise"] = no_praise_order[subject]
            for board, rows in results.items():
                table = TABLES.get(board, "other_statistics")
                ordered = sorted(rows, key=lambda item: (-item[1]["score"], item[1]["name"], item[0]))
                for rank, (subject, data) in enumerate(ordered, 1):
                    record = (period, subject, rank, data["score"], encode(data))
                    if table == "other_statistics":
                        db.execute("INSERT INTO other_statistics VALUES (?,?,?,?,?,?)", (board, *record))
                    else:
                        db.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?)", record)


def rankings(db, kind="actor", period="lifetime", limit=25, weights=None):
    table = TABLES.get(kind, "other_statistics")
    extra = " AND category=?" if table == "other_statistics" else ""
    params = (period, kind) if extra else (period,)
    results = [{"subject": row["subject"], "rank": row["rank"], **json.loads(row["details"])}
               for row in db.execute(f"SELECT * FROM {table} WHERE period=?{extra} ORDER BY rank", params)]
    if weights:
        for item in results:
            item["alternative_score"] = weighted_score(item.get("components", []), weights)
        results.sort(key=lambda item: (item["alternative_score"] is None, -(item["alternative_score"] or 0), item["rank"]))
        for alternative_rank, item in enumerate(results, 1):
            item["rank_change"] = item["rank"] - alternative_rank
    return results[:limit]


def quality(db):
    tests = {
        "films": "SELECT count(*) FROM films",
        "watched": "SELECT count(*) FROM films WHERE watched=1",
        "rated": "SELECT count(*) FROM personal_ratings",
        "watchlisted": "SELECT count(*) FROM watchlist",
        "imdb": "SELECT count(*) FROM films WHERE imdb_id IS NOT NULL",
        "tmdb": "SELECT count(*) FROM films WHERE tmdb_id IS NOT NULL",
        "watched_with_imdb": "SELECT count(*) FROM films WHERE watched=1 AND imdb_id IS NOT NULL",
        "rated_with_imdb": "SELECT count(*) FROM personal_ratings r JOIN films f ON f.id=r.film_id WHERE f.imdb_id IS NOT NULL",
        "watchlisted_with_imdb": "SELECT count(*) FROM watchlist w JOIN films f ON f.id=w.film_id WHERE f.imdb_id IS NOT NULL",
        "watched_with_cast": "SELECT count(*) FROM films WHERE watched=1 AND cast_coverage IS NOT NULL",
        "rated_with_cast": "SELECT count(*) FROM personal_ratings r JOIN films f ON f.id=r.film_id WHERE f.cast_coverage IS NOT NULL",
        "cast_coverage": "SELECT count(*) FROM films WHERE cast_coverage IS NOT NULL",
        "crew_coverage": "SELECT count(DISTINCT film_id) FROM film_credits WHERE role IN ('director','writer','cinematographer','composer')",
        "unmatched": "SELECT count(*) FROM films WHERE imdb_id IS NULL",
        "ambiguous": "SELECT count(*) FROM (SELECT f.id FROM films f JOIN match_candidates c ON c.film_id=f.id WHERE f.imdb_id IS NULL GROUP BY f.id HAVING count(*)>1)",
        "possible_duplicate_films": "SELECT coalesce(sum(n-1),0) FROM (SELECT count(*) n FROM films GROUP BY normalized,year HAVING n>1)",
        "inactive_diary_rows": "SELECT count(*) FROM diary_entries WHERE active=0",
        "unresolved_metadata": "SELECT count(*) FROM films WHERE imdb_id IS NULL OR cast_coverage IS NULL",
        "imdb_principals_only": "SELECT count(*) FROM films WHERE cast_coverage='IMDb principals only'",
    }
    summary = {name: db.execute(query).fetchone()[0] for name, query in tests.items()}
    summary["datasets"] = [dict(row) for row in db.execute("SELECT * FROM dataset_versions ORDER BY dataset")]
    result = db.execute("SELECT max(finished_at) FROM sync_history WHERE operation='sync' AND status='ok'").fetchone()
    summary["last_successful_sync"] = result[0]
    latest = db.execute("""SELECT operation,status,finished_at,detail FROM sync_history WHERE
        status IN ('ok','partial','failed') AND operation IN ('sync','enrich') ORDER BY id DESC LIMIT 1""").fetchone()
    summary["last_run"] = {**dict(latest), "detail": json.loads(latest["detail"] or "{}")} if latest else None
    return summary
