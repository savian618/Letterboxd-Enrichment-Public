"""Command-line entry point. Logs exclude source record contents and credentials."""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

import httpx

from .analytics import quality, rankings, rebuild
from .config import load
from .database import backup, checkpoint, connect, encode
from .google import Google
from .legacy import import_legacy
from .recommendations import recommend
from .tmdb import enrich as enrich_tmdb
from .synchronization import import_drive, import_local, now, recover, refresh, save, sync


class RetryingClient(httpx.Client):
    def request(self, method, url, **options):
        if method not in {"GET", "HEAD"}:
            return super().request(method, url, **options)
        for attempt in range(4):
            try:
                response = super().request(method, url, **options)
                if response.status_code not in {429, 500, 502, 503, 504} or attempt == 3:
                    return response
                after = response.headers.get("Retry-After", "")
                sleep(min(45, int(after)) if after.isdigit() else 2 ** attempt)
            except httpx.RequestError:
                if attempt == 3:
                    raise
                sleep(2 ** attempt)


def arguments(argv=None):
    parser = argparse.ArgumentParser(prog="python -m film_engine")
    parser.add_argument("--config", default="config.local.yaml" if Path("config.local.yaml").is_file() else "config.yaml")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output", type=Path, help="Write full command result to a private local JSON file")
    sub = parser.add_subparsers(dest="command", required=True)
    importer = sub.add_parser("import")
    importer.add_argument("zip", type=Path, nargs="*")
    importer.add_argument("--drive", action="store_true")
    importer.add_argument("--legacy", action="store_true")
    importer.add_argument("--legacy-json", type=Path, action="append", default=[])
    synchronizer = sub.add_parser("sync")
    synchronizer.add_argument("--rss-file", type=Path)
    enrichment = sub.add_parser("enrich")
    enrichment.add_argument("--full", action="store_true")
    enrichment.add_argument("--datasets", type=Path)
    enrichment.add_argument("--tmdb-only", action="store_true")
    rank = sub.add_parser("rank")
    rank.add_argument("--kind", default="actor")
    rank.add_argument("--year", default="lifetime")
    rank.add_argument("--limit", type=int, default=25)
    rank.add_argument("--weights", nargs=5, type=float)
    recommendation = sub.add_parser("recommend")
    recommendation.add_argument("--limit", type=int, default=10)
    validation = sub.add_parser("validate")
    validation.add_argument("--endpoints", action="store_true")
    for name in ("backup", "restore", "publish", "init-backup"):
        entry = sub.add_parser(name)
        if name == "publish":
            layout = entry.add_mutually_exclusive_group()
            layout.add_argument("--actors-only", action="store_true")
            layout.add_argument("--full", action="store_true")
        if name in {"backup", "restore"}:
            entry.add_argument("location", nargs="?")
    return parser.parse_args(argv)


def endpoint_status(http, settings):
    base = f"https://letterboxd.com/{settings['username']}/"
    paths = ("", "films/", "films/ratings/", "films/diary/", "films/reviews/", "watchlist/")
    urls = dict(zip(("profile", "films", "ratings", "diary", "reviews", "watchlist"), (base + x for x in paths)))
    urls.update({"rss": settings["rss"], "export_settings": "https://letterboxd.com/settings/data/"})
    result = {}
    for name, url in urls.items():
        try:
            response = http.get(url)
            result[name] = {"status": response.status_code, "sign_in": "/sign-in" in response.url.path}
        except httpx.RequestError as failure:
            result[name] = {"error": type(failure).__name__}
    return result


def execute(db, http, google, settings, args):
    command = args.command
    if command == "import":
        counts = {}
        for source in args.legacy_json:
            counts[source.name] = import_legacy(db, source.name, json.loads(source.read_text()),
                                                settings["plus_adjustment"],
                                                history=not checkpoint(db, "snapshot:latest"))
        if args.legacy:
            if not google:
                raise ValueError("Google credentials are required")
            counts["legacy"] = google.legacy(db, settings["plus_adjustment"])
        counts["local"] = import_local(db, settings["exports"], args.zip, settings["plus_adjustment"])
        if args.drive:
            if not google:
                raise ValueError("Google credentials are required")
            counts["drive"] = import_drive(db, google, settings)
        return counts
    if command == "sync":
        return sync(db, http, google, settings, args.rss_file)
    if command == "enrich":
        if args.tmdb_only:
            if not settings["tmdb"]:
                raise ValueError("TMDB_API_READ_TOKEN is required for cast enrichment")
            result = enrich_tmdb(db, http, settings["tmdb"], settings["region"], refresh=args.full)
            rebuild(db, settings)
            return {"tmdb": result}
        return refresh(db, http, google, settings, args.full, args.datasets)
    if command == "rank":
        if args.weights and (min(args.weights) < 0 or sum(args.weights) <= 0):
            raise ValueError("Invalid sensitivity weights")
        rebuild(db, settings)
        return rankings(db, args.kind, args.year, args.limit, args.weights)
    if command == "recommend":
        return recommend(db, settings, now().astimezone(ZoneInfo(settings["timezone"])).date(), args.limit)
    if command == "validate":
        result = quality(db)
        if args.endpoints:
            result["endpoints"] = endpoint_status(http, settings)
        return result
    if command == "publish":
        if not google or not settings["sheets"]:
            raise ValueError("Google credentials and the reporting spreadsheet ID are required")
        return {"changed_rows": 0 if args.dry_run else google.publish(db, actors_only=args.actors_only, full=args.full)}
    if command == "backup":
        if args.dry_run:
            return {"validated": True}
        return {"bytes": save(db, google, args.location or settings["backup_location"])}
    if command == "init-backup":
        if not google or not settings["drive_folder"]:
            raise ValueError("Google credentials and the backup folder ID are required")
        if args.dry_run:
            return {"validated": True}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "film-engine-state.zip"
            backup(db, path)
            file_id = google.create_backup(settings["drive_folder"], path)
            google.upload_backup(file_id, path)
        return {"backup_location": f"drive:{file_id}"}
    raise ValueError("Unknown command")


def tracked(db, http, google, settings, args):
    started = now().isoformat()
    timer = monotonic()
    pending = db.execute("INSERT INTO sync_history(operation,started_at,status) VALUES (?,?,'running')",
                         (args.command, started)).lastrowid
    db.commit()
    try:
        with db:
            result = execute(db, http, google, settings, args)
            provider = result.get("tmdb") if isinstance(result, dict) else None
            partial = isinstance(result, dict) and (result.get("rss_error") or
                                                   (isinstance(provider, dict) and provider.get("failed")))
            details = {"seconds": round(monotonic() - timer, 2)}
            if isinstance(result, dict) and args.command in {"sync", "enrich"}:
                details.update({key: result[key] for key in ("rss_error", "tmdb", "imdb") if key in result})
            db.execute("UPDATE sync_history SET status=?,finished_at=?,detail=? WHERE id=?",
                       ("partial" if partial else "ok", now().isoformat(), encode(details), pending))
        return result, bool(partial)
    except Exception as failure:
        with db:
            db.execute("UPDATE sync_history SET status='failed',finished_at=?,detail=? WHERE id=?",
                       (now().isoformat(), encode({"error": type(failure).__name__,
                       "seconds": round(monotonic() - timer, 2)}), pending))
        raise


def main(argv=None):
    args = arguments(argv)
    os.umask(0o077)
    try:
        settings = load(args.config)
        with RetryingClient(timeout=httpx.Timeout(45, connect=15), follow_redirects=True,
                            transport=httpx.HTTPTransport(retries=2),
                            headers={"User-Agent": "PrivateFilmEngine/0.1"}) as http:
            google = Google(http, settings) if settings["google_oauth"] or settings["google_service_account"] else None
            with tempfile.TemporaryDirectory() as temporary:
                target = Path(settings["database"])
                if args.dry_run:
                    working = Path(temporary) / "dry-run.sqlite"
                    if target.exists():
                        with closing(sqlite3.connect(target)) as source, closing(sqlite3.connect(working)) as dest:
                            source.backup(dest)
                    target = working
                if args.command == "restore":
                    recover(google, args.location or settings["backup_location"], target)
                    result, partial = {"restored": True, "dry_run": args.dry_run}, False
                else:
                    with closing(connect(target)) as db:
                        result, partial = tracked(db, http, google, settings, args)
        if args.output:
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        if isinstance(result, list):
            result = {"rows": len(result), "details": "Use --output for the full private report"}
        print(encode(result))
        return 2 if partial else 0
    except Exception as failure:
        event = {"command": args.command, "error": type(failure).__name__}
        if isinstance(failure, httpx.HTTPStatusError):
            event["status"] = failure.response.status_code
        print(encode(event), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
