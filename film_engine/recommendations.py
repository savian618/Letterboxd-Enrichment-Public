"""Explainable watchlist recommendations using smoothed collection preferences."""
import html
import re
from collections import defaultdict
from datetime import timedelta
from statistics import mean

from .analytics import collection, rankings
from .database import encode

POSITIVE = {"love", "loved", "favorite", "excellent", "wonderful", "great", "brilliant", "fun"}
NEGATIVE = {"hate", "hated", "boring", "awful", "dull", "terrible", "disappointing"}


def features(film):
    metadata = film["metadata"]
    for category, values in (("genre", metadata.get("genres")), ("country", metadata.get("countries")),
                             ("language", [metadata.get("language")]), ("theme", metadata.get("keywords"))):
        for value in set(values or ()) - {None, ""}:
            yield category, value
    for (role, key), (_, weight, _) in film["credits"].items():
        if role in {"director", "actor"} and weight and weight >= 0.5:
            yield role, key


def provider_name(name):
    folded = re.sub(r"[^a-z0-9]+", "", name.casefold().replace("+", " plus"))
    return {"hbomax": "max", "appletvplus": "appletv", "primevideo": "amazonprimevideo"}.get(folded, folded)


def recommend(db, config, today, limit=10, record=True):
    films = collection(db)
    reviews = defaultdict(list)
    for row in db.execute("SELECT film_id,body FROM reviews JOIN diary_entries ON id=entry_id WHERE active=1"):
        words = set(re.findall(r"[a-z]+", html.unescape(re.sub(r"<[^>]*>", " ", row["body"])).lower()))
        reviews[row["film_id"]].append(max(-0.3, min(0.3, 0.1 * (len(words & POSITIVE) - len(words & NEGATIVE)))))
    profile = defaultdict(list)
    for film in films.values():
        if film["preference"] is None and not film["liked"]:
            continue
        repeated = len({row["watched_on"] for row in film["viewings"]}) > 1 or any(
            row["rewatch"] for row in film["viewings"])
        preference = (film["preference"] if film["preference"] is not None else 3.5)
        preference += 0.25 * bool(film["liked"]) + 0.15 * repeated
        preference += mean(reviews[film["id"]]) if reviews[film["id"]] else 0
        for feature in features(film):
            profile[feature].append(min(5, preference))
    named = {row["id"]: row["name"] for row in db.execute("SELECT id,name FROM people")}
    favorites = {(kind, row["subject"]): row["score"] for kind in ("actor", "director")
                 for row in rankings(db, kind, limit=10000)}
    recent = {row[0] for row in db.execute("SELECT film_id FROM recommendation_history WHERE recommended_on>=? AND recommended_on<?",
                                          ((today - timedelta(days=30)).isoformat(), today.isoformat()))}
    subscriptions = {provider_name(name) for name in config["subscriptions"]}
    candidates = []
    for film in films.values():
        if not film["watchlisted"] or (film["watched"] and not config["allow_rewatches"]) or film["id"] in recent:
            continue
        evidence = []
        for feature in sorted(features(film)):
            samples = profile[feature]
            category, subject = feature
            if samples:
                score = sum(value - 3.5 for value in samples) / (len(samples) + 5)
                score += (favorites.get(feature, 50) - 50) / 100
                evidence.append((score, f"{category}: {named.get(subject) or subject}", len(samples)))
        biggest = sorted(evidence, reverse=True)[:5]
        available = [row["provider"] for row in db.execute("""SELECT provider,kind FROM streaming_availability
                         WHERE film_id=? AND region=? AND refreshed_at>=? AND kind IN ('flatrate','ads')""", (film["id"], config["region"], (today - timedelta(days=21)).isoformat()))
                     if (row["kind"] == "flatrate" and provider_name(row["provider"]) in subscriptions)
                     or (row["kind"] == "ads" and config["allow_ads"])]
        theme = config.get("seasonal_genres", {}).get(today.month)
        seasonal = bool(theme and theme in (film["metadata"].get("genres") or []))
        score = 50 + (mean([item[0] for item in biggest]) * 22 if biggest else 0) + 8 * bool(available) + 5 * seasonal
        reason = [item[1] for item in biggest if item[0] > 0]
        if available:
            reason.append("Available on " + ", ".join(sorted(set(available))))
        if seasonal:
            reason.append(f"{today.strftime('%B')} theme: {theme}")
        candidates.append({"id": film["id"], "title": film["title"], "score": min(100, max(0, round(score, 2))),
                           "confidence": round(min(0.95, sum(item[2] for item in biggest) / 50), 3),
                           "reason": reason or ["On your watchlist"], "genres": film["metadata"].get("genres") or []})
    selected = []
    genres = defaultdict(int)
    while candidates and len(selected) < limit:
        chosen = max(candidates, key=lambda item: (
            item["score"] - 3 * max((genres[genre] for genre in item["genres"]), default=0),
            item["confidence"], -item["id"]))
        candidates.remove(chosen)
        selected.append(chosen)
        for genre in chosen["genres"]:
            genres[genre] += 1
        if record:
            db.execute("INSERT OR REPLACE INTO recommendation_history VALUES (?,?,?,?,?)",
                       (chosen["id"], today.isoformat(), chosen["score"], encode(chosen["reason"]), chosen["confidence"]))
    return selected
