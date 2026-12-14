"""Performer review evidence and leaderboard variants."""
import html
import re

ORIGINAL_WEIGHTS = (0.40, 0.25, 0.20, 0.10, 0.05)
PERFORMANCE = r"(?:performances?|acting|portrayal|delivery|screen presence|as [\w’'-]+)"
PRAISE = r"(?:excellent|exceptional|incredible|amazing|great|good|brilliant|outstanding|terrific|phenomenal|fantastic|superb|wonderful|impressive|standout|transfixing|mesmerizing|stellar|captivating|magnetic|unbelievable|perfect|genuinely good|so good|really good|killed it|knocked it out|steals? the show|nailed it)"
NEGATION = re.compile(r"\b(?:not|never|hardly|isn't|wasn't|weren't|didn't|couldn't|wouldn't|overrated|but)\b", re.I)


def performance_praise(name, review):
    """Conservative explicit attribution. Keep review text private."""
    if not name or len(name.split()) < 2 or not review:
        return False
    subject = re.escape(name).replace(r"\ ", r"\s+").replace(r"\.", r"\.?")
    subject = rf"(?<!\w){subject}(?!\w)"
    possessive = r"['’]s\s+"
    directly = [
        rf"{subject}\s+(?:(?:is|was|were|sounds?|looks?|feels?)\s+(?:(?:absolutely|really|so|just|truly|especially|simply|quite)\s+)?)?{PRAISE}\b",
        rf"{subject}{possessive}{PERFORMANCE}[^,;!?]{{0,36}}\b{PRAISE}\b",
        rf"\b{PRAISE}\s+{PERFORMANCE}\s+(?:by|from)\s+{subject}",
        rf"{subject}\s+(?:gives?|gave|delivers?|delivered|puts in)\s+(?:an?\s+)?{PRAISE}\s+{PERFORMANCE}",
        rf"\b(?:loved|love|adored)\s+{subject}\s+(?:in (?:this|the film|the movie)|as\s+\w+)",
        rf"{subject}\s+as\s+[\w’'-]+\s+(?:is|was)\s+{PRAISE}\b",
    ]
    text = html.unescape(re.sub(r"<[^>]*>", " ", review))
    text = re.sub(r"(?<=[A-Z])\.(?=\s+[A-Z])", "", text)
    for clause in re.split(r"[!?;\n]|(?<![A-Z])\.(?:\s|$)", text):
        if not NEGATION.search(clause) and any(re.search(pattern, clause, re.I) for pattern in directly):
            return True
    return False


def weighted_score(components, weights):
    available = [(value, weight) for value, weight in zip(components, weights) if value is not None]
    denominator = sum(weight for _, weight in available)
    return sum(value * weight for value, weight in available) / denominator if denominator else None


def performer_boards(items, name, baseline, high_prior, config, as_of, lifetime):
    from .analytics import affinity
    watched = [(film, weight, confidence) for film, weight, confidence in items if film["watched"]]
    if not watched:
        return {}
    praised = [film for film, _, _ in watched
               if any(performance_praise(name, review) for review in film.get("reviews", ()))]
    praise = [film["title"] for film in praised]
    praised_ids = {film["id"] for film in praised}
    boosted = [(dict(film, preference=min(5, film["preference"] + config["actor_praise_bonus"]),
                     actor_praise_bonus=config["actor_praise_bonus"]), weight, confidence)
               if film["preference"] is not None and film["id"] in praised_ids else (film, weight, confidence)
               for film, weight, confidence in items]
    scored = affinity(boosted, baseline, high_prior, config)
    most = dict(scored or {}, name=name, score=len(watched), watched=len(watched),
                rated=sum(film["rating"] is not None for film, _, _ in watched),
                effective_count=sum(weight for _, weight, _ in watched), praise=praise)
    boards = {"most_watched_actor": most} if lifetime else {}
    if not scored:
        return boards
    original = affinity(items, baseline, high_prior, config)
    scored.update(name=name, score=round(weighted_score(scored["components"], config["actor_weights"]), 4),
                  praise=praise, original_score=round(weighted_score(original["components"], ORIGINAL_WEIGHTS), 4),
                  revised_without_praise=round(weighted_score(original["components"], config["actor_weights"]), 4))
    if scored["rated"] >= 5:
        boards["actor"] = scored
    elif scored["rated"] >= 2:
        boards["emerging_actor"] = dict(scored, score=round(scored["bayesian_average"] * 20, 4))
    if lifetime and scored["rated"] >= 2:
        boards["quality_actor"] = dict(scored, score=round(scored["bayesian_average"] * 20, 4))
    if lifetime:
        earliest = as_of.year - config["actor_contemporary_years"] + 1
        recent_items = [(film, weight, confidence) for film, weight, confidence in boosted
                        if film["year"] is not None and earliest <= film["year"] <= as_of.year]
        contemporary = affinity(recent_items, baseline, high_prior, config)
        if contemporary and contemporary["rated"] >= 2:
            contemporary.update(name=name, score=round(weighted_score(contemporary["components"],
                                                                     config["actor_weights"]), 4),
                                praise=[film["title"] for film in praised if earliest <= (film["year"] or 0) <= as_of.year])
            boards["contemporary_actor"] = contemporary
    return boards
