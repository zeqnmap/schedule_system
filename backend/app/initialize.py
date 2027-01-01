"""Create the first owner and publish a new, empty installation atomically."""

from contextlib import closing
from getpass import getpass
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from sqlalchemy import URL, create_engine, event
from sqlalchemy.orm import Session

from . import database, migrations
from .startup import create_initial_owner


def initialize(target: Path, login: str, password: str | None = None) -> None:
    if target.exists() or target.is_symlink():
        raise FileExistsError("schedule.db уже существует. Для обновления запустите скрипт без --init-empty.")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = target.with_name(target.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise FileExistsError("Рядом с schedule.db остался журнал SQLite. Проверьте прежнюю установку.")

    if password is None:
        password = os.getenv("ADMIN_PASSWORD", "")
        if not password and sys.stdin.isatty():
            password = getpass("Пароль первого владельца: ")
            if password != getpass("Повторите пароль: "):
                raise ValueError("Пароли не совпадают.")

    with TemporaryDirectory(prefix=".elunavi-init-", dir=target.parent) as temp:
        staged = Path(temp) / target.name
        staged.touch(mode=0o600)
        engine = create_engine(URL.create("sqlite", database=str(staged)))
        event.listen(engine, "connect", database.enable_sqlite_foreign_keys)
        try:
            migrations.upgrade(engine)
            with Session(engine) as db:
                create_initial_owner(db, login, password)
        finally:
            engine.dispose()

        with closing(sqlite3.connect(staged.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Проверка новой базы SQLite не пройдена.")
        try:
            os.link(staged, target)
        except FileExistsError as exc:
            raise FileExistsError("schedule.db появилась во время установки. Существующая база сохранена.") from exc


def main() -> None:
    try:
        initialize(Path("/app/data/schedule.db"), os.getenv("ADMIN_LOGIN", "admin"))
    except (OSError, RuntimeError, ValueError, EOFError) as exc:
        raise SystemExit(f"ELUNAVI: {exc}") from exc
    print("Схема SQLite создана. Можно войти под учётной записью владельца.")


if __name__ == "__main__":
    main()
