import csv
import gzip
import io
import json
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from film_engine.analytics import affinity, quality, rankings, rebuild
from film_engine.database import backup, connect, restore
from film_engine.enrichment import credit, person, refresh_imdb
from film_engine.google import Google, MARKER, reports
from film_engine.ingestion import film, import_zip, ingest_rss, parse_rss, save_rating
from film_engine.recommendations import recommend
from film_engine.config import load

RSS = """<rss version="2.0" xmlns:letterboxd="https://letterboxd.com" xmlns:tmdb="https://themoviedb.org">
<channel><item><guid>letterboxd-review-777</guid><link>https://letterboxd.com/test-profile/film/amelie/</link>
<pubDate>Mon, 07 Dec 2026 12:00:00 +0000</pubDate><letterboxd:filmTitle>Amélie</letterboxd:filmTitle>
<letterboxd:filmYear>2001</letterboxd:filmYear><letterboxd:memberRating>{rating}</letterboxd:memberRating>
<letterboxd:watchedDate>2026-12-06</letterboxd:watchedDate><letterboxd:rewatch>Yes</letterboxd:rewatch>
<tmdb:movieId>194</tmdb:movieId><description>{rating}+</description></item></channel></rss>"""


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "test.sqlite")) as connection:
        yield connection


@pytest.fixture
def config():
    return load(Path(__file__).parents[1] / "config.yaml")


def dataset(path, name, header, records):
    with gzip.open(path / f"{name}.tsv.gz", "wt", encoding="utf-8", newline="") as stream:
        csv.writer(stream, delimiter="\t").writerows([header.split(), *records])


def zip_fixture(path, archive):
    with zipfile.ZipFile(path, "w") as output:
        for filename, rows in archive.items():
            stream = io.StringIO()
            csv.writer(stream).writerows(rows)
            output.writestr("letterboxd-export/" + filename, stream.getvalue())


def test_zip_rss_duplicate_and_rewatch(db, tmp_path):
    archive = tmp_path / "export.zip"
    base = ["Name", "Year", "Letterboxd URI"]
    film_row = ["Amélie", "2001", "https://boxd.it/abc"]
    other = ["Other", "2020", "https://boxd.it/def"]
    zip_fixture(archive, {
        "watched.csv": [base, film_row],
        "watchlist.csv": [base, other],
        "likes/films.csv": [base, film_row],
        "diary.csv": [base + ["Watched Date", "Rating", "Rewatch", "Tags"],
                      film_row + ["2026-09-03", "3.5", "No", "fall"],
                      film_row + ["2026-12-06", "4", "Yes", "fall"]],
        "reviews.csv": [base + ["Watched Date", "Rating", "Review"],
                        film_row + ["2026-12-06", "4", "4+"]],
    })
    assert import_zip(db, archive, 0.25)["diary.csv"] == 2
    assert import_zip(db, archive, 0.25) == {}
    assert db.execute("SELECT COUNT(*) FROM films").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM diary_entries").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM liked_films").fetchone()[0] == 1
    first = RSS.format(rating="4").encode()
    parsed = next(parse_rss(first))
    assert (parsed["tmdb"], parsed["rewatch"], parsed["uri"]) == (194, 1, "https://letterboxd.com/film/amelie/")
    assert ingest_rss(db, first, 0.25) == 1
    assert ingest_rss(db, first, 0.25) == 0
    assert ingest_rss(db, RSS.format(rating="4.5").encode(), 0.25) == 1
    assert tuple(db.execute("SELECT rating,preference FROM personal_ratings").fetchone()) == (4.5, 4.75)
    assert db.execute("SELECT COUNT(*) FROM diary_entries").fetchone()[0] == 2


def test_authoritative_watchlist(db, tmp_path):
    first = tmp_path / "first.zip"
    second = tmp_path / "second.zip"
    header = ["Name", "Year", "Letterboxd URI"]
    zip_fixture(first, {"watchlist.csv": [header, ["One", "2021", "https://boxd.it/a"]]})
    zip_fixture(second, {"watchlist.csv": [header]})
    import_zip(db, first, 0.25, "2026-01-01")
    import_zip(db, second, 0.25, "2026-02-01")
    assert quality(db)["watchlisted"] == 0


def test_bulk_alias_ambiguity_and_filtered_credits(db, tmp_path):
    foreign = film(db, "Le Fabuleux Destin d’Amélie Poulain", 2001)
    ambiguous = film(db, "The Return", 2020)
    dataset(tmp_path, "title.akas", "titleId title", [
        ("tt1", "Le Fabuleux Destin d’Amélie Poulain"), ("tt99", "Irrelevant")])
    dataset(tmp_path, "title.basics", "tconst titleType primaryTitle originalTitle startYear runtimeMinutes genres", [
        ("tt1", "movie", "Amélie", "Amelie", "2001", "122", "Comedy,Romance"),
        ("tt2", "movie", "The Return", "The Return", "2020", r"\N", r"\N"),
        ("tt3", "movie", "The Return", "The Return", "2020", r"\N", r"\N"),
        ("tt99", "movie", "Irrelevant", "Irrelevant", "2010", r"\N", r"\N")])
    dataset(tmp_path, "title.principals", "tconst ordering nconst category characters", [
        ("tt1", 1, "nm1", "actress", '["Amélie"]'), ("tt99", 1, "nm99", "actor", r"\N")])
    dataset(tmp_path, "title.crew", "tconst directors writers", [("tt1", "nm2", "nm2")])
    dataset(tmp_path, "name.basics", "nconst primaryName", [("nm1", "Audrey Tautou"), ("nm2", "Jean-Pierre Jeunet"), ("nm99", "Else")])
    dataset(tmp_path, "title.ratings", "tconst averageRating numVotes", [("tt1", 8.3, 108)])
    refresh_imdb(db, None, tmp_path)
    refresh_imdb(db, None, tmp_path)
    assert tuple(db.execute("SELECT imdb_id, cast_coverage FROM films WHERE id=?", (foreign,)).fetchone()) == ("tt1", "IMDb principals only")
    assert db.execute("SELECT imdb_id FROM films WHERE id=?", (ambiguous,)).fetchone()[0] is None
    assert quality(db)["ambiguous"] == 1
    assert quality(db)["crew_coverage"] == 1
    assert db.execute("SELECT count(*) FROM people").fetchone()[0] == 2
    assert db.execute("SELECT count(*) FROM film_credits").fetchone()[0] == 3
    assert db.execute("SELECT count(*) FROM dataset_versions").fetchone()[0] == 6


def test_rank_bayes_role_weight_and_audience(db, config):
    for index in range(7):
        key = film(db, f"Film {index}", 2020)
        db.execute("UPDATE films SET watched=1 WHERE id=?", (key,))
        save_rating(db, key, 4.5 if index < 5 else 3, "2026-01-01", "test", "4.5+", 0.25)
        for actor in ("nm1", "nm2"):
            person(db, actor, actor, imdb_id=actor)
        credit(db, key, "nm1", "actor", "imdb", 1 if index < 5 else 11)
        if index in (0, 1, 2):
            credit(db, key, "nm2", "actress", "imdb", 3)
        if index >= 5:
            db.execute("INSERT INTO manual_overrides(film_id,person_id,field,value,source,verified_at) VALUES (?,?,'role','cameo','manual',NULL)", (key, "nm1"))
    rebuild(db, config)
    leader, = rankings(db)
    assert leader["rated"] == leader["watched"] == leader["effective_count"] == 5
    baseline = (5 * 4.75 + 2 * 3) / 7
    assert leader["bayesian_average"] == pytest.approx((5 * 4.75 + 5 * baseline) / 10)
    assert leader["components"][-1] is None
    assert rankings(db, "emerging_actor")[0]["rated"] == 3
    assert rankings(db, period="2026", weights=[1, 0, 0, 0, 0])[0]["alternative_score"] == pytest.approx(leader["bayesian_average"] * 20)
    assert leader["imdb_gap"] is None


def test_backup_recovery_checksum(db, tmp_path):
    film(db, "Amélie", 2001)
    db.commit()
    snapshot, restored = tmp_path / "snapshot.zip", tmp_path / "restored.sqlite"
    backup(db, snapshot)
    restore(snapshot, restored)
    with closing(sqlite3.connect(restored)) as recovered:
        assert recovered.execute("SELECT title FROM films").fetchone()[0] == "Amélie"
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(snapshot) as original, zipfile.ZipFile(bad, "w") as corrupt:
        corrupt.writestr("manifest.json", original.read("manifest.json"))
        corrupt.writestr("films.sqlite", b"invalid")
    with pytest.raises(ValueError, match="checksum"):
        restore(bad, restored)


def test_google_raw_no_public_review_logging(db, config):
    key = film(db, "A film", 2000)
    payloads = []
    def fake(request):
        payloads.append((request.url.path, json.loads(request.content) if request.content else {}))
        return httpx.Response(200, json={})
    with httpx.Client(transport=httpx.MockTransport(fake)) as http:
        google = Google(http, config)
        google.headers = lambda: {"Authorization": "Bearer fake"}
        google.write_ranges("dummy", [{"range": "'Report'!A2", "values": [[key, "=1+1"]]}])
    assert payloads[0][1]["valueInputOption"] == "RAW"
    assert reports(db)["Film Index"][0][0] == MARKER
    assert reports(db)["Film Index"][1][0] == key


def test_recommend_missing_provider_data(db, config):
    from datetime import date
    key = film(db, "Unseen", 2024)
    db.execute("INSERT INTO watchlist VALUES (?,NULL)", (key,))
    other = film(db, "Seen", 2022)
    db.execute("UPDATE films SET watched=1 WHERE id=?", (other,))
    db.execute("INSERT INTO watchlist VALUES (?,NULL)", (other,))
    result = recommend(db, config, date(2026, 12, 14))
    assert [item["title"] for item in result] == ["Unseen"]
    assert result[0]["confidence"] == 0
    assert recommend(db, config, date(2026, 12, 15)) == []


def test_smaller_snapshot_marks_removed_entries_inactive(db, tmp_path):
    first = tmp_path / "older.zip"
    second = tmp_path / "newer.zip"
    header = ["Name", "Year", "Letterboxd URI", "Rating", "Watched Date", "Date"]
    row = ["One", "2021", "https://boxd.it/a", "4", "2026-01-01", "2026-01-02"]
    zip_fixture(first, {"ratings.csv": [header, row], "diary.csv": [header, row], "reviews.csv": [header]})
    zip_fixture(second, {"ratings.csv": [header], "diary.csv": [header], "reviews.csv": [header]})
    import_zip(db, first, 0.25, "2026-01-10")
    import_zip(db, second, 0.25, "2026-02-01")
    assert quality(db)["rated"] == 0
    assert quality(db)["inactive_diary_rows"] == 1


def test_google_publisher_leaves_existing_legacy_columns_and_unchanged_rows(db, config, monkeypatch):
    config["sheets"] = "master"
    google = Google(None, config)
    generated = [[MARKER, "title"], [1, "Movie"], [2, "New name"]]
    monkeypatch.setattr("film_engine.google.reports", lambda _: {"Movies": generated})
    existing = {"Movies": [["Existing column"], ["Manual data"]],
                "Engine Movies": [[MARKER, "title"], [1, "Movie"], [2, "Old name"]]}
    def props(_):
        return {tab: {"sheetId": index, "gridProperties": {"rowCount": 100, "columnCount": 2}}
                for index, tab in enumerate([*existing, "Manual Overrides"])}
    def values(_, tab, address):
        return [[existing[tab][0][0]]] if address == "A1:A1" else existing[tab]
    monkeypatch.setattr(google, "properties", props)
    monkeypatch.setattr(google, "values", values)
    writes = []
    monkeypatch.setattr(google, "write_ranges", lambda _, ranges: writes.extend(ranges))
    assert google.publish(db, full=True) == 1
    assert writes == [{"range": "'Engine Movies'!A3", "values": [[2, "New name"]]}]
    assert existing["Movies"][1] == ["Manual data"]


def test_cli_fixture_and_configurable_plus(tmp_path, monkeypatch, config):
    from film_engine.__main__ import main
    target = tmp_path / "state.sqlite"
    monkeypatch.setenv("FILM_ENGINE_DATABASE", str(target))
    archive = tmp_path / "history.zip"
    header = ["Name", "Year", "Letterboxd URI", "Rating", "Watched Date", "Date", "Review"]
    zip_fixture(archive, {"reviews.csv": [header, ["Amélie", "2001", "https://boxd.it/abc",
                                                  "3.5", "2026-12-01", "2026-12-01", "3.5+"]],
                          "ratings.csv": [header, ["Amélie", "2001", "https://boxd.it/abc", "3.5", "", "2026-12-01"]]})
    assert main(["import", str(archive)]) == 0
    assert main(["import", str(archive)]) == 0
    output = tmp_path / "report.json"
    assert main(["--output", str(output), "validate"]) == 0
    assert json.loads(output.read_text())["rated"] == 1
    with closing(connect(target)) as db:
        rebuild(db, {**config, "plus_adjustment": 0.5})
        values = db.execute("SELECT rating,preference FROM personal_ratings").fetchone()
        assert tuple(values) == (3.5, 4.0)


def test_drive_snapshot_upload_verifies_remote_checksum(tmp_path, config):
    import hashlib
    snapshot = tmp_path / "snapshot.zip"
    snapshot.write_bytes(b"fixture snapshot")
    def fake(request):
        body = request.read()
        return httpx.Response(200, json={"id": "abc", "size": str(len(body)),
                                         "md5Checksum": hashlib.md5(body).hexdigest()})
    with httpx.Client(transport=httpx.MockTransport(fake)) as http:
        google = Google(http, config)
        google.headers = lambda: {"Authorization": "Bearer fake"}
        google.upload_backup("abc", snapshot)


def test_tmdb_conflict_preserves_verified_id_and_metadata(db):
    from film_engine.tmdb import enrich
    key = film(db, "Verified", 2001, tmdb=194)
    db.execute("UPDATE films SET imdb_id='tt1',verified_at='2026-01-01',metadata=? WHERE id=?",
               ('{"runtime":120}', key))
    def fake(request):
        return httpx.Response(200, json={"imdb_id": "tt2", "runtime": 99})
    with httpx.Client(transport=httpx.MockTransport(fake)) as http:
        result = enrich(db, http, "mock", "US")
    assert result["unresolved"] == 1
    assert tuple(db.execute("SELECT imdb_id,metadata FROM films WHERE id=?", (key,)).fetchone()) == (
        "tt1", '{"runtime":120}')
    assert db.execute("SELECT imdb_id FROM match_candidates WHERE film_id=?", (key,)).fetchone()[0] == "tt2"


def test_performance_praise_requires_explicit_actor_attribution():
    from film_engine.actors import performance_praise
    actor = "Michael B. Jordan"
    assert performance_praise(actor, "<p>Michael B. Jordan was phenomenal. The film dragged.</p>")
    assert performance_praise(actor, "An incredible performance by Michael B. Jordan.")
    assert not performance_praise(actor, "The film was phenomenal. Michael B. Jordan plays twin brothers.")
    assert not performance_praise(actor, "Michael B. Jordan wasn't great.")
    assert not performance_praise("Amy Adams", "Amy Adams' movie was fantastic.")


def test_actor_boards_score_without_viewing_recency(db, config):
    from datetime import date
    from film_engine.actors import weighted_score
    for index in range(6):
        key = film(db, f"Example {index}", 2014)
        db.execute("UPDATE films SET watched=1 WHERE id=?", (key,))
        save_rating(db, key, 4, "2026-12-01", "test", "", 0.25)
        person(db, "nm1", "Example Performer", imdb_id="nm1")
        credit(db, key, "nm1", "actor", "imdb", 1)
        if index < 2:
            dated = "2014-12-01" if index == 0 else "2026-12-01"
            db.execute("""INSERT INTO diary_entries(film_id,identity,watched_on,rating,source)
                VALUES (?,?,?,?,?)""", (key, str(key), dated, 4, "test"))
    rebuild(db, config, as_of=date(2026, 12, 14))
    row = rankings(db)[0]
    assert len(row["components"]) == 5
    db.execute("UPDATE films SET year=2025")
    rebuild(db, config, as_of=date(2026, 12, 14))
    assert rankings(db, "contemporary_actor")[0]["score"] == row["score"]
    assert rankings(db, "quality_actor")[0]["score"] == 80
    assert rankings(db, "most_watched_actor")[0]["score"] == 6
    assert weighted_score([80, 60, 40, 70, None], config["actor_weights"]) == pytest.approx(55 / 0.85)


def test_tmdb_tv_cast_uses_external_id_and_aggregate_credits(db):
    from film_engine.tmdb import enrich
    key = film(db, "A Series", 2020)
    db.execute("UPDATE films SET imdb_id='tt1',watched=1 WHERE id=?", (key,))
    def fake(request):
        if request.url.path.endswith("/find/tt1"):
            return httpx.Response(200, json={"movie_results": [], "tv_results": [{"id": 45}]})
        assert request.url.path.endswith("/tv/45")
        return httpx.Response(200, json={"external_ids": {"imdb_id": "tt1"}, "aggregate_credits":
            {"cast": [{"id": 86, "name": "Example Performer", "roles": [{"character": "Example"}]}]}})
    with httpx.Client(transport=httpx.MockTransport(fake)) as http:
        assert enrich(db, http, "mock", "US")["updated"] == 1
    assert db.execute("SELECT tmdb_id FROM films").fetchone()[0] is None
    assert db.execute("SELECT characters FROM film_credits").fetchone()[0] == "Example"
