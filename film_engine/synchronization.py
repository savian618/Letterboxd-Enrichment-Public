"""Orchestrate incremental synchronization and durable restore/save."""
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from .analytics import quality, rebuild
from .database import backup, checkpoint, encode, restore
from .enrichment import refresh_imdb
from .ingestion import import_zip, ingest_rss
from .tmdb import enrich


def now():
    return datetime.now(timezone.utc)


def import_local(db, folder, paths, plus):
    if not paths:
        paths = sorted(Path(folder).glob("*.zip"), key=lambda path: (path.stat().st_mtime, path.name))
    result = {}
    for path in paths:
        path = Path(path)
        sequence = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
        for name, count in import_zip(db, path, plus, sequence).items():
            result[name] = result.get(name, 0) + count
    return result


def import_drive(db, google, settings):
    if not settings["drive_folder"]:
        return 0
    files = sorted((file for file in google.list_folder(settings["drive_folder"])
                    if file["name"].lower().endswith(".zip") and
                    not file["name"].lower().startswith("film-engine-")),
                   key=lambda file: (file["modifiedTime"], file["id"]))
    imported = 0
    for file in files:
        identity = f"drive:{file['id']}:{file.get('md5Checksum') or file['modifiedTime']}"
        if checkpoint(db, identity):
            continue
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.zip"
            google.download(file["id"], path, max_bytes=96 * 1024 * 1024)
            imported += bool(import_zip(db, path, settings["plus_adjustment"], file["modifiedTime"]))
            checkpoint(db, identity, "checked")
    return imported


def sync(db, http, google, settings, rss_file=None):
    result = {"exports": import_local(db, settings["exports"], [], settings["plus_adjustment"])}
    if google:
        result["drive_exports"] = import_drive(db, google, settings)
        if settings["sheets"]:
            result["overrides"] = google.read_overrides(db)
    try:
        if rss_file:
            result["rss_entries"] = ingest_rss(db, Path(rss_file).read_bytes(), settings["plus_adjustment"])
        else:
            headers = {}
            etag = checkpoint(db, "rss:etag")
            if etag:
                headers["If-None-Match"] = etag
            response = http.get(settings["rss"], headers=headers)
            if response.status_code != 304:
                response.raise_for_status()
                result["rss_entries"] = ingest_rss(db, response.content, settings["plus_adjustment"])
                if response.headers.get("etag"):
                    checkpoint(db, "rss:etag", response.headers["etag"])
            result.setdefault("rss_entries", 0)
    except (httpx.HTTPError, ValueError) as failure:
        result["rss_error"] = type(failure).__name__
    result["tmdb"] = enrich(db, http, settings["tmdb"], settings["region"], limit=60)
    rebuild(db, settings)
    return result


def refresh(db, http, google, settings, force=False, local=None):
    if google and settings["sheets"]:
        google.read_overrides(db)
    last = checkpoint(db, "imdb:bulk")
    should_download = not last or datetime.fromisoformat(last) <= now() - timedelta(days=settings["bulk_interval_days"])
    result = {"imdb": {}, "tmdb": enrich(db, http, settings["tmdb"], settings["region"], refresh=force, limit=None if force else 200)}
    if local or force or should_download:
        result["imdb"] = refresh_imdb(db, http, local)
        if result["imdb"]:
            checkpoint(db, "imdb:bulk", now().isoformat())
    rebuild(db, settings)
    result["coverage"] = quality(db)
    return result


def remote_id(location):
    if not location or not location.startswith("drive:"):
        return None
    candidate = location[6:]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", candidate):
        raise ValueError("Invalid backup Drive file ID")
    return candidate


def save(db, google, location):
    if not location:
        raise ValueError("DATABASE_BACKUP_LOCATION is required")
    if file_id := remote_id(location):
        if not google:
            raise ValueError("Google credentials are required for Drive backup")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "film-engine-state.zip"
            backup(db, path)
            google.upload_backup(file_id, path)
            return path.stat().st_size
    path = Path(location)
    live_database = db.execute("PRAGMA database_list").fetchone()[2]
    if live_database and path.resolve() == Path(live_database).resolve():
        raise ValueError("Backup location must differ from the live SQLite database")
    backup(db, path)
    return path.stat().st_size


def recover(google, location, target):
    if not location:
        raise ValueError("DATABASE_BACKUP_LOCATION is required")
    if file_id := remote_id(location):
        if not google:
            raise ValueError("Google credentials are required for Drive restore")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "film-engine-state.zip"
            google.download(file_id, path)
            restore(path, target)
    else:
        restore(location, target)
