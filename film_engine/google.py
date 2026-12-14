"""Authorized Drive persistence and non-destructive spreadsheet reporting."""
import hashlib
import json
import re
from time import sleep
from uuid import uuid4
from pathlib import Path
from urllib.parse import quote

from .analytics import quality, rankings
from .database import checkpoint, encode
from .legacy import import_legacy, override, rows
from .enrichment import ROLE_TIERS

DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
MARKER = "Film Engine Key"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly",
          "https://www.googleapis.com/auth/drive.file",
          "https://www.googleapis.com/auth/spreadsheets"]


class Google:
    def __init__(self, http, settings):
        self.http = http
        self.settings = settings
        self.credentials = None

    def headers(self):
        if self.credentials is None:
            from google.auth.transport.requests import Request
            from google.oauth2 import credentials, service_account
            self.refresh_request = Request()
            if self.settings["google_oauth"]:
                self.credentials = credentials.Credentials.from_authorized_user_info(
                    json.loads(self.settings["google_oauth"]), scopes=SCOPES)
            elif self.settings["google_service_account"]:
                self.credentials = service_account.Credentials.from_service_account_info(
                    json.loads(self.settings["google_service_account"]), scopes=SCOPES)
            else:
                raise ValueError("Google credentials are required")
        headers = {}
        self.credentials.before_request(self.refresh_request, "GET", DRIVE, headers)
        return headers

    def request(self, method, url, **kwargs):
        headers = {**self.headers(), **kwargs.pop("headers", {})}
        for attempt in range(4):
            response = self.http.request(method, url, headers=headers, **kwargs)
            if response.status_code != 429 or attempt == 3 or "content" in kwargs:
                break
            delay = response.headers.get("Retry-After", "")
            sleep(min(60, int(delay)) if delay.isdigit() else 2 ** attempt)
        response.raise_for_status()
        return response.json() if response.content else {}

    def list_folder(self, folder):
        if not re.fullmatch(r"[\w-]+", folder):
            raise ValueError("Invalid Drive folder ID")
        token = None
        while True:
            result = self.request("GET", DRIVE + "/files", params={
                "q": f"'{folder}' in parents and trashed=false",
                "fields": "nextPageToken,files(id,name,mimeType,createdTime,modifiedTime,md5Checksum,size)",
                "pageSize": 1000, "includeItemsFromAllDrives": "true", "supportsAllDrives": "true",
                **({"pageToken": token} if token else {}),
            })
            yield from result.get("files", ())
            token = result.get("nextPageToken")
            if not token:
                break

    def download(self, file_id, path, max_bytes=512 * 1024 * 1024):
        with self.http.stream("GET", f"{DRIVE}/files/{quote(file_id, safe='')}",
                              params={"alt": "media", "supportsAllDrives": "true"}, headers=self.headers()) as response:
            response.raise_for_status()
            count = 0
            with Path(path).open("wb") as output:
                for data in response.iter_bytes():
                    count += len(data)
                    if count > max_bytes:
                        raise ValueError("Drive download exceeds configured size limit")
                    output.write(data)

    def create_backup(self, folder, path):
        if self.settings["google_service_account"] and not self.settings["google_oauth"]:
            result = self.request("GET", f"{DRIVE}/files/{folder}",
                                  params={"fields": "driveId", "supportsAllDrives": "true"})
            if not result.get("driveId"):
                raise ValueError("Drive backups require user OAuth or a shared drive")
        return self.request("POST", f"{DRIVE}/files", params={"fields": "id", "supportsAllDrives": "true"},
                            json={"name": Path(path).name, "mimeType": "application/zip", "parents": [folder]})["id"]

    def upload_backup(self, file_id, path):
        path = Path(path)
        expected_size = path.stat().st_size
        with path.open("rb") as source:
            result = self.request("PATCH", f"{UPLOAD}/files/{file_id}",
                                  params={"uploadType": "media", "supportsAllDrives": "true",
                                          "fields": "id,size,md5Checksum"},
                                  headers={"Content-Type": "application/zip", "Content-Length": str(expected_size)},
                                  content=iter(lambda: source.read(1024 * 1024), b""))
            source.seek(0)
            local_md5 = hashlib.file_digest(source, "md5").hexdigest()
        if result.get("id") != file_id or int(result.get("size", -1)) != expected_size or result.get("md5Checksum") != local_md5:
            raise ValueError("Drive did not confirm the uploaded backup checksum")

    def properties(self, book):
        data = self.request("GET", f"{SHEETS}/{book}",
                            params={"fields": "sheets(properties(sheetId,title,gridProperties))"})
        return {entry["properties"]["title"]: entry["properties"] for entry in data.get("sheets", ())}

    def values(self, book, tab, address=""):
        qualified = "'" + tab.replace("'", "''") + "'" + (f"!{address}" if address else "")
        return self.request("GET", f"{SHEETS}/{book}/values/{quote(qualified, safe='')}",
                            params={"valueRenderOption": "FORMATTED_VALUE" if not address else "UNFORMATTED_VALUE"}).get("values", [])

    def legacy(self, db, plus):
        result = {}
        for book in (self.settings["registry"], self.settings["sheets"]):
            if not book:
                continue
            tabs = {}
            for title in set(self.properties(book)) & {"Movies", "Credits", "Notes", "Watched", "Ratings",
                                                        "Diary", "Reviews", "Watchlist", "Liked Films", "Film Index"}:
                data = self.values(book, title)
                if data and data[0][0] != MARKER:
                    tabs[title] = data
            result[book] = import_legacy(db, book, tabs, plus, history=not checkpoint(db, "snapshot:latest"))
        return result

    def read_overrides(self, db):
        book = self.settings["sheets"]
        titles = self.properties(book)
        tab = "Manual Overrides"
        if tab not in titles:
            return 0
        grid = self.values(book, tab)
        if not grid or grid[0][:4] != ["Film ID", "Person ID", "Field", "Value"]:
            return 0
        count = 0
        for row in rows(grid):
            key = int(row["Film ID"]) if str(row.get("Film ID", "")).isdigit() else None
            field = row.get("Field")
            value = str(row.get("Value") or "").strip()
            identity = str(row.get("Person ID") or "").strip()
            if not key or not db.execute("SELECT 1 FROM films WHERE id=?", (key,)).fetchone():
                continue
            if field == "imdb_id" and re.fullmatch(r"tt\d+", value):
                previous = db.execute("SELECT imdb_id FROM films WHERE id=?", (key,)).fetchone()[0]
                if previous != value:
                    db.execute("DELETE FROM film_credits WHERE film_id=? AND source='imdb'", (key,))
                    db.execute("DELETE FROM external_ratings WHERE film_id=? AND source='imdb'", (key,))
                    db.execute("DELETE FROM metadata_sources WHERE film_id=? AND source='imdb'", (key,))
                    db.execute("UPDATE films SET cast_coverage=NULL WHERE id=? AND cast_coverage='IMDb principals only'", (key,))
                    db.execute("UPDATE films SET metadata='{}' WHERE id=? AND NOT EXISTS (SELECT 1 FROM metadata_sources WHERE film_id=?)", (key, key))
                    from .enrichment import put_metadata
                    remaining = db.execute("SELECT source,payload FROM metadata_sources WHERE film_id=? LIMIT 1", (key,)).fetchone()
                    if remaining:
                        put_metadata(db, key, remaining["source"], json.loads(remaining["payload"]))
                db.execute("""UPDATE films SET imdb_id=?,verified_at=coalesce(verified_at,CURRENT_TIMESTAMP),
                    match_method='manual',confidence=1 WHERE id=?""", (value, key))
                identity = ""
            elif field == "role" and value in ROLE_TIERS:
                if not db.execute("SELECT 1 FROM film_credits WHERE film_id=? AND person_id=?", (key, identity)).fetchone():
                    continue
            else:
                continue
            override(db, key, identity, field, value, "manual", str(row.get("Verified Date") or "") or None,
                     1, "user override")
            count += 1
        return count

    def publish(self, db, actors_only=False, full=False):
        book = self.settings["sheets"]
        tabs = self.properties(book)
        changed = 0
        grids = actor_reports(db) if actors_only else reports(db) if full else {"Film Catalog": film_catalog(db), "Sync Status": sync_status(db)}
        for preferred, grid in grids.items():
            tab = preferred
            header = self.values(book, tab, "A1:A1") if tab in tabs else []
            if tab in tabs and header != [[MARKER]]:
                tab = "Engine " + tab
                if tab in tabs and self.values(book, tab, "A1:A1") != [[MARKER]]:
                    raise ValueError("Engine reporting tab has an unrecognized header")
            if tab not in tabs:
                proposed = sum(p["gridProperties"]["rowCount"] * p["gridProperties"]["columnCount"] for p in tabs.values())
                if proposed + max(100, len(grid)) * len(grid[0]) > 9_500_000:
                    raise ValueError("Reporting tabs would approach the spreadsheet cell limit")
                tabs[tab] = self.create_tab(book, tab, grid[0], max(100, len(grid)))
            if len(grid) > tabs[tab]["gridProperties"]["rowCount"]:
                size = tabs[tab]["gridProperties"]
                total = sum(p["gridProperties"]["rowCount"] * p["gridProperties"]["columnCount"] for p in tabs.values())
                if total + (len(grid) - size["rowCount"]) * size["columnCount"] > 9_500_000:
                    raise ValueError("Reporting growth would approach the spreadsheet cell limit")
                self.request("POST", f"{SHEETS}/{book}:batchUpdate", json={"requests": [
                    {"updateSheetProperties": {"properties": {"sheetId": tabs[tab]["sheetId"],
                        "gridProperties": {"rowCount": len(grid)}}, "fields": "gridProperties.rowCount"}}]})
                size["rowCount"] = len(grid)
            old = self.values(book, tab, f"A1:{column(len(grid[0]))}{tabs[tab]['gridProperties']['rowCount']}")
            pending = []
            for index in range(max(len(grid), len(old))):
                width = len(grid[0])
                row = grid[index] if index < len(grid) else [""] * width
                previous = old[index] if index < len(old) else []
                if row == (previous + [""] * width)[:width]:
                    continue
                pending.append({"range": f"'{tab}'!A{index + 1}", "values": [row]})
                changed += 1
                if len(pending) >= 150:
                    self.write_ranges(book, pending)
                    pending = []
            if pending:
                self.write_ranges(book, pending)
        if "Manual Overrides" not in tabs:
            self.create_tab(book, "Manual Overrides",
                            ["Film ID", "Person ID", "Field", "Value", "Verified Date", "Notes"], 200)
        return changed

    def create_tab(self, book, title, headers, rows):
        key = uuid4().int % 2_000_000_000
        properties = {"title": title, "sheetId": key, "gridProperties": {
            "rowCount": rows, "columnCount": len(headers), "frozenRowCount": 1}}
        self.request("POST", f"{SHEETS}/{book}:batchUpdate", json={"requests": [
            {"addSheet": {"properties": properties}},
            {"updateCells": {"start": {"sheetId": key, "rowIndex": 0, "columnIndex": 0},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": value},
                    "userEnteredFormat": {"textFormat": {"bold": True}}} for value in headers]}],
                "fields": "userEnteredValue,userEnteredFormat.textFormat.bold"}},
        ]})
        return properties

    def write_ranges(self, book, data):
        return self.request("POST", f"{SHEETS}/{book}/values:batchUpdate",
                            json={"valueInputOption": "RAW", "data": data})


def column(number):
    result = ""
    while number:
        number, digit = divmod(number - 1, 26)
        result = chr(65 + digit) + result
    return result


def reports(db):
    queries = {
        "Film Index": """SELECT f.id,f.title,f.year,f.uri,f.watched,w.film_id IS NOT NULL AS watchlisted,
            r.rating,f.imdb_id,f.tmdb_id FROM films f LEFT JOIN personal_ratings r ON r.film_id=f.id
            LEFT JOIN watchlist w ON w.film_id=f.id ORDER BY f.id""",
        "Movies": "SELECT id,title,year,imdb_id,tmdb_id,cast_coverage,match_method,confidence,verified_at,metadata FROM films ORDER BY id",
        "Credits": """SELECT c.film_id||':'||c.person_id||':'||c.role||':'||c.source id,c.film_id,c.person_id,p.name,
            c.role,c.source,c.billing,c.characters,c.estimated_tier,c.confidence,
            o.value AS override_tier,o.source AS override_source,o.confidence AS override_confidence,o.method AS override_method
            FROM film_credits c JOIN people p ON p.id=c.person_id LEFT JOIN manual_overrides o
            ON o.film_id=c.film_id AND o.person_id=c.person_id AND o.field='role' ORDER BY c.film_id,c.person_id,c.role,c.source LIMIT 30000""",
        "Ratings": "SELECT film_id,rating,preference,rated_at,source FROM personal_ratings ORDER BY film_id",
        "Diary": "SELECT id,film_id,watched_on,published_at,rating,rewatch,tags FROM diary_entries WHERE active=1 ORDER BY id",
        "Reviews": "SELECT r.entry_id,d.film_id,d.watched_on,r.body FROM reviews r JOIN diary_entries d ON d.id=r.entry_id WHERE d.active=1 ORDER BY r.entry_id",
        "Watchlist": "SELECT w.film_id,f.title,w.added_on FROM watchlist w JOIN films f ON f.id=w.film_id ORDER BY w.film_id",
        "Liked Films": "SELECT l.film_id,f.title,l.added_on FROM liked_films l JOIN films f ON f.id=l.film_id ORDER BY l.film_id",
        "Enrichment Queue": """SELECT f.id,f.title,f.year,f.imdb_id,f.cast_coverage,
            (SELECT group_concat(imdb_id || ' ' || method || ' ' || confidence, '; ')
             FROM match_candidates c WHERE c.film_id=f.id) candidates
             FROM films f WHERE f.imdb_id IS NULL OR f.cast_coverage IS NULL OR EXISTS
             (SELECT 1 FROM match_candidates c WHERE c.film_id=f.id AND c.method LIKE '%conflict') ORDER BY f.id""",
        "Recommendations": """SELECT r.film_id,f.title,r.score,r.confidence,r.explanation,r.recommended_on
            FROM recommendation_history r JOIN films f ON f.id=r.film_id WHERE r.recommended_on=
            (SELECT max(recommended_on) FROM recommendation_history) ORDER BY r.score DESC,r.film_id""",
        "Audience Gaps": """SELECT f.id,f.title,r.rating,imdb.rating/2 AS imdb_stars,tmdb.rating/2 AS tmdb_stars,
            r.rating-imdb.rating/2 AS imdb_gap,r.rating-tmdb.rating/2 AS tmdb_gap FROM films f
            JOIN personal_ratings r ON r.film_id=f.id
            LEFT JOIN external_ratings imdb ON imdb.film_id=f.id AND imdb.source='imdb'
            LEFT JOIN external_ratings tmdb ON tmdb.film_id=f.id AND tmdb.source='tmdb'
            WHERE imdb.rating IS NOT NULL OR tmdb.rating IS NOT NULL ORDER BY f.id""",
    }
    for title, query in queries.items():
        cursor = db.execute(query)
        yield_grid = [[MARKER, *[field[0] for field in cursor.description[1:]]]]
        for row in cursor:
            yield_grid.append([value[:49000] if isinstance(value, str) else value if value is not None else "" for value in row])
        queries[title] = yield_grid
    columns = ["name", "rank", "score", "watched", "rated", "effective_count", "average",
               "adjusted_average", "bayesian_average", "five_star", "high_count", "high_percentage", "rating_stddev",
               "rewatches", "highest", "lowest", "watchlist", "metadata_coverage", "confidence", "imdb_gap", "tmdb_gap"]
    for tab, categories in {
        "Director Rankings": ["director"],
        "Crew Rankings": ["writer", "cinematographer", "composer", "collaboration"],
        "Genre Analytics": ["genre", "decade"], "Country Analytics": ["country", "language"],
    }.items():
        data = [[MARKER, "category", *columns]]
        for category in categories:
            for item in rankings(db, kind=category, limit=500):
                values = [item.get(field) for field in columns]
                data.append([f"{category}:{item['subject']}", category, *[
                    encode(value) if isinstance(value, (list, dict)) else value if value is not None else "" for value in values]])
        queries[tab] = data
    queries["Sync Status"] = sync_status(db)
    queries.update(actor_reports(db))
    return queries


def film_catalog(db):
    grid = [[MARKER, "Title", "Year", "Letterboxd URL", "Watched", "Watchlisted", "My rating",
             "IMDb ID", "TMDB ID", "Genres", "Runtime", "Countries", "Language",
             "IMDb rating", "TMDB rating", "Cast coverage"]]
    for row in db.execute("""SELECT f.*, r.rating, w.film_id IS NOT NULL AS watchlisted,
            imdb.rating AS imdb_rating, tmdb.rating AS tmdb_rating
            FROM films f LEFT JOIN personal_ratings r ON r.film_id=f.id
            LEFT JOIN watchlist w ON w.film_id=f.id
            LEFT JOIN external_ratings imdb ON imdb.film_id=f.id AND imdb.source='imdb'
            LEFT JOIN external_ratings tmdb ON tmdb.film_id=f.id AND tmdb.source='tmdb'
            ORDER BY f.id"""):
        metadata = json.loads(row["metadata"])
        values = [row["id"], row["title"], row["year"], row["uri"], row["watched"], row["watchlisted"],
                  row["rating"], row["imdb_id"], row["tmdb_id"], ", ".join(metadata.get("genres") or []),
                  metadata.get("runtime"), ", ".join(metadata.get("countries") or []), metadata.get("language"),
                  row["imdb_rating"], row["tmdb_rating"], row["cast_coverage"]]
        grid.append(["" if value is None else value for value in values])
    return grid


def sync_status(db):
    return [[MARKER, "Value"]] + [
        [key, encode(value) if isinstance(value, (list, dict)) else value if value is not None else ""]
        for key, value in quality(db).items()]


def actor_reports(db):

    labels = {
        "Lifetime Actor Affinity": "actor",
        "Contemporary Actor Affinity": "contemporary_actor",
        "Quality-only Actor Affinity": "quality_actor",
        "Most-watched Actors": "most_watched_actor",
        "Emerging Actor Favorites": "emerging_actor",
    }
    reports = {}
    for title, kind in labels.items():
        if kind == "most_watched_actor":
            grid = [[MARKER, "Rank", "Performer", "Watched", "Rated", "Effective films"]]
            for item in rankings(db, kind, limit=None):
                grid.append([item["subject"], item["rank"], item["name"], item["watched"],
                             item["rated"], item["effective_count"]])
        else:
            grid = [[MARKER, "Rank", "Performer", "Score", "Watched", "Rated", "Effective films",
                     "Bayesian rating", "Five-star films", "4.5+ films", "Rating component",
                     "Volume component", "High rating component", "Consistency component",
                     "Rewatch component", "Rewatched films", "Explicit praise"]]
            for item in rankings(db, kind, limit=None):
                grid.append([item["subject"], item["rank"], item["name"], item["score"], item["watched"],
                             item["rated"], item["effective_count"], round(item["bayesian_average"], 4),
                             item["five_star"], item["high_count"],
                             *[round(value, 4) if value is not None else "" for value in item["components"]],
                             item["rewatches"], ", ".join(item["praise"])])
        reports[title] = grid
    sensitivity = [[MARKER, "Performer", "Original rank on same credits", "Original score",
                    "Revised rank without praise", "Revised score without praise", "Revised rank",
                    "Revised score", "Rank gain", "Explicit praise films"]]
    for item in rankings(db, "actor", limit=None):
        sensitivity.append([item["subject"], item["name"], item["original_rank_same_credits"],
                            item["original_score"], item["revised_rank_without_praise"],
                            item["revised_without_praise"], item["rank"], item["score"],
                            item["original_rank_same_credits"] - item["rank"], len(item["praise"])])
    reports["Actor Sensitivity"] = sensitivity
    return reports
