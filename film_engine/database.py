"""SQLite connections, migrations and atomic, validated snapshot files."""
import hashlib
import json
import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path


def digest(value):
    return hashlib.sha256(value).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def file_digest(path):
    checksum = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        for migration in sorted(Path(__file__).with_name("migrations").glob("*.sql")):
            version = int(migration.name.split("_", 1)[0])
            if version > db.execute("PRAGMA user_version").fetchone()[0]:
                db.executescript(
                    f"BEGIN IMMEDIATE;\n{migration.read_text()}\nPRAGMA user_version={version};\nCOMMIT;"
                )
    except Exception:
        db.close()
        raise
    return db


def backup(db, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        snapshot = Path(directory) / "films.sqlite"
        with closing(sqlite3.connect(snapshot)) as copy:
            db.backup(copy)
            verify(copy)
            version = copy.execute("PRAGMA user_version").fetchone()[0]
        staged = Path(directory) / "snapshot.zip"
        with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot, "films.sqlite")
            archive.writestr("manifest.json", encode({"sha256": file_digest(snapshot), "schema": version}))
        replace(staged, target)


def replace(source, target):
    with source.open("rb") as stream:
        os.fsync(stream.fileno())
    os.replace(source, target)
    directory = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def verify(db):
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Database snapshot failed integrity checks")


def restore(archive_path, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        with zipfile.ZipFile(archive_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            staged = Path(archive.extract("films.sqlite", directory))
        if file_digest(staged) != manifest["sha256"]:
            raise ValueError("Database snapshot checksum mismatch")
        latest = max(int(p.name.split("_", 1)[0]) for p in Path(__file__).with_name("migrations").glob("*.sql"))
        with closing(sqlite3.connect(f"file:{staged.as_posix()}?mode=ro", uri=True)) as db:
            verify(db)
            if db.execute("PRAGMA user_version").fetchone()[0] != manifest["schema"] or not 1 <= manifest["schema"] <= latest:
                raise ValueError("Unsupported database snapshot schema")
        if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-journal", "-shm")):
            raise ValueError("Close database writers before restoring")
        replace(staged, target)


def checkpoint(db, key, value=None):
    if value is None:
        row = db.execute("SELECT value FROM checkpoints WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    db.execute("INSERT OR REPLACE INTO checkpoints VALUES (?,?)", (key, str(value)))
