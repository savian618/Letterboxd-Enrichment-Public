"""Conservative title candidate generation and selection."""
from collections import defaultdict
from difflib import SequenceMatcher

from .ingestion import normalize

try:
    from rapidfuzz.fuzz import ratio
except ImportError:
    def ratio(left, right):
        return 100 * SequenceMatcher(None, left, right).ratio()


class Candidates:
    def __init__(self, films):
        self.films = {row["id"]: row for row in films}
        self.exact = defaultdict(list)
        self.tokens = defaultdict(set)
        self.results = defaultdict(dict)
        for key, film in self.films.items():
            title = normalize(film["title"])
            self.exact[title].append(key)
            for token in set(title.split()):
                if len(token) >= 4 and film["year"] is not None:
                    self.tokens[(film["year"], token)].add(key)

    def add(self, imdb_id, title, year, method, include_fuzzy=False):
        if not title:
            return
        name = normalize(title)
        for key in self.exact.get(name, ()):
            known_year = self.films[key]["year"]
            if known_year is None or year is None:
                self.record(key, imdb_id, method, 0.82)
            elif (difference := abs(year - known_year)) <= 2:
                self.record(key, imdb_id, method, 0.99 if difference == 0 else 0.92 - 0.03 * difference)
        if not include_fuzzy or year is None:
            return
        nearby = set()
        for token in name.split():
            if len(token) >= 4:
                for nearby_year in range(year - 2, year + 3):
                    nearby.update(self.tokens.get((nearby_year, token), ()))
        for key in nearby:
            film = self.films[key]
            if film["year"] is None or abs(year - film["year"]) > 2:
                continue
            score = ratio(name, normalize(film["title"])) / 100
            if name != normalize(film["title"]) and score >= 0.85:
                self.record(key, imdb_id, "fuzzy", score * 0.87)

    def record(self, key, imdb_id, method, score):
        previous = self.results[key].get(imdb_id)
        if previous is None or score > previous[0]:
            self.results[key][imdb_id] = (score, method)

    def ranked(self, key):
        return sorted(
            ((imdb_id, method, score) for imdb_id, (score, method) in self.results[key].items()),
            key=lambda candidate: (-candidate[2], candidate[0]),
        )[:15]


def accepted(ranked):
    return bool(ranked and ranked[0][2] >= 0.98 and
                (len(ranked) == 1 or ranked[0][2] - ranked[1][2] >= 0.06))
