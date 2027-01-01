"""Check the database revision or migrate a prepared SQLite database with a backup."""

from __future__ import annotations

import argparse
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from . import database
from .migrations import CURRENT_REVISION, current_revision, upgrade


def _database_path() -> Path:
    url = make_url(database.SQLALCHEMY_DATABASE_URL)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise SystemExit("Set SCHEDULE_DATABASE_URL to an existing SQLite file.")
    path = Path(url.database).resolve()
    if not path.is_file():
        raise SystemExit(f"Database file does not exist: {path}")
    return path


def _read_revision(path: Path) -> str | None:
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))
    try:
        return current_revision(engine)
    finally:
        engine.dispose()


def backup_database(source: Path, label: str = "pre-migration") -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    with tempfile.NamedTemporaryFile(prefix=f"{source.name}.{label}-{stamp}-", suffix=".bak",
                                     dir=source.parent, delete=False) as file:
        backup = Path(file.name)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(backup)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("The SQLite backup did not pass quick_check.")
    except Exception:
        backup.unlink(missing_ok=True)
        raise
    return backup


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Report schema compatibility without changing the database.")
    mode.add_argument("--backup", action="store_true", help="Back up a database already on the current revision.")
    mode.add_argument("--expect", metavar="REVISION", help="Refuse migration unless the source has this revision.")
    args = parser.parse_args()
    source = _database_path()
    before = _read_revision(source)
    if args.check:
        print(f"Database: {source}. Found: {before or 'none'}. Expected: {CURRENT_REVISION}.")
        raise SystemExit(0 if before == CURRENT_REVISION else 1)
    if args.backup:
        if before != CURRENT_REVISION:
            raise SystemExit(f"Cannot back up for deployment: found {before or 'none'}, expected {CURRENT_REVISION}.")
        print(f"Backup: {backup_database(source, label='pre-deploy')}", flush=True)
        return
    if args.expect is not None and before != args.expect:
        raise SystemExit(f"Expected source revision {args.expect}, found {before or 'none'}. Database unchanged.")
    if before == CURRENT_REVISION:
        print(f"Database is already at {CURRENT_REVISION}; no changes made.")
        return
    if before is not None and before > CURRENT_REVISION:
        raise SystemExit(f"Database revision {before} is newer than {CURRENT_REVISION}. Database unchanged.")
    backup = backup_database(source)
    print(f"Backup: {backup}", flush=True)
    changed = upgrade()
    print(f"Migration complete: {CURRENT_REVISION} (changed={changed}).")


if __name__ == "__main__":
    main()
