"""Keep consistent, dated snapshots of the persistent SQLite database."""

import asyncio
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta
import logging
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from sqlalchemy.engine import make_url

from .. import database

BACKUP_INTERVAL = timedelta(days=3)
CHECK_INTERVAL_SECONDS = 300
BACKUP_TIMEZONE = ZoneInfo("Europe/Minsk")
logger = logging.getLogger(__name__)


def backup_if_due(source: Path, *, now: datetime | None = None) -> Path | None:
    import fcntl

    folder = source.parent / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    with (folder / f".{source.name}.lock").open("a+b") as lock:
        # A second server process can skip the check while the first copies.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None

        current = now or datetime.now(BACKUP_TIMEZONE)
        pattern = f"{source.stem}_[0-9][0-9]-[0-9][0-9]-[0-9][0-9][0-9][0-9]{source.suffix}"
        last_backup = max((path.stat().st_mtime for path in folder.glob(pattern) if path.is_file()), default=None)
        if last_backup is not None and current.timestamp() - last_backup < BACKUP_INTERVAL.total_seconds():
            return None

        date_label = current.astimezone(BACKUP_TIMEZONE).strftime("%d-%m-%Y")
        destination = folder / f"{source.stem}_{date_label}{source.suffix}"
        if destination.exists():
            return None

        with TemporaryDirectory(prefix=".copy-", dir=folder) as temp:
            staged = Path(temp) / destination.name
            staged.touch(mode=0o600)
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live:
                with closing(sqlite3.connect(staged)) as snapshot:
                    live.backup(snapshot, pages=256)
                    if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
                        raise sqlite3.DatabaseError("Проверка резервной копии SQLite не пройдена")
            os.replace(staged, destination)
        return destination


async def run_periodic_backups(source: Path, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            snapshot = await asyncio.to_thread(backup_if_due, source)
            if snapshot is not None:
                logger.info("Создана резервная копия SQLite: %s", snapshot.name)
        except (OSError, sqlite3.Error):
            logger.exception("Не удалось создать резервную копию SQLite")

        try:
            await asyncio.wait_for(stop.wait(), timeout=CHECK_INTERVAL_SECONDS)
        except TimeoutError:
            pass


@asynccontextmanager
async def backup_lifespan(_app):
    url = make_url(database.SQLALCHEMY_DATABASE_URL)
    if (os.getenv("APP_ENV", "").lower() not in {"production", "prod"}
            or url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:"):
        yield
        return

    stop = asyncio.Event()
    task = asyncio.create_task(run_periodic_backups(Path(url.database).resolve(), stop))
    try:
        yield
    finally:
        stop.set()
        await task
