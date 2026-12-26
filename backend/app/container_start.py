"""Prepare the database and persistent secrets, then start the server."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from tempfile import TemporaryDirectory

from .log_config import configure_logging


logger = logging.getLogger("backend.app.container_start")


def is_bootstrap_password_configured(password: str) -> bool:
    return password.strip().casefold() not in {'', 'change_me', 'change-me-now'}


def fail(message: str, *, reason: str) -> None:
    logger.error("event=container_start_failed reason=%s", reason)
    raise SystemExit(f"elunavi: {message}")


def create_empty_database(path: Path) -> None:
    from sqlalchemy import create_engine

    from .migrations import upgrade

    with TemporaryDirectory(dir=path.parent) as directory:
        candidate = Path(directory) / path.name
        candidate.touch(mode=0o600)
        engine = create_engine(f"sqlite:///{candidate}")
        try:
            upgrade(engine)
        finally:
            engine.dispose()
        try:
            os.link(candidate, path)
        except FileExistsError:
            pass


def prepare(data: Path = Path('/app/data')) -> None:
    db_path = data / 'schedule.db'
    admin_password = os.getenv('ADMIN_PASSWORD', '')
    if not db_path.is_file():
        if db_path.exists() or db_path.is_symlink():
            fail('Путь /app/data/schedule.db должен указывать на обычный файл базы SQLite.', reason="invalid_database_path")
        demo = os.environ.get('ELUNAVI_DEMO') == 'true'
        empty = os.environ.get('ELUNAVI_INIT_EMPTY') == 'true'
        if not (demo or empty):
            fail('База /app/data/schedule.db не найдена. Для демо задайте ELUNAVI_DEMO=true '
                 'в .env и используйте отдельный каталог данных. Для рабочей установки '
                 'проверьте ELUNAVI_DATA_DIR и поместите туда подготовленную schedule.db.', reason="database_missing")
        if not is_bootstrap_password_configured(admin_password):
            fail('Для первого запуска задайте собственный ADMIN_PASSWORD в .env.', reason="admin_password_missing")
        if demo:
            from .demo_data import create_demo_database

            try:
                create_demo_database(db_path)
            except SystemExit:
                logger.error("event=container_start_failed reason=demo_seed_failed")
                raise
        else:
            create_empty_database(db_path)
    try:
        with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True) as db:
            user_count = db.execute('SELECT count(*) FROM users').fetchone()[0]
            has_mfa_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_mfa'").fetchone()
            has_mfa = bool(has_mfa_table and db.execute(
                'SELECT 1 FROM user_mfa WHERE secret_encrypted IS NOT NULL LIMIT 1'
            ).fetchone())
    except sqlite3.Error as exc:
        fail(f'Не удалось прочитать базу: {exc}', reason="database_unreadable")

    if not user_count and not is_bootstrap_password_configured(admin_password):
        fail('В базе нет пользователей: задайте собственный ADMIN_PASSWORD в .env для первого входа.', reason="admin_password_missing")

    secret_path = data / '.elunavi-session-secret'
    if not os.environ.get('SESSION_SECRET'):
        if not secret_path.exists():
            if has_mfa:
                fail('В базе включена 2FA: укажите прежний SESSION_SECRET в .env.', reason="session_secret_required")
            try:
                fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as file:
                    file.write(secrets.token_hex(32))
            except FileExistsError:
                pass
            except OSError as exc:
                fail(f'Не удалось сохранить секрет в data: {exc}', reason="session_secret_write_failed")
        try:
            session_secret = secret_path.read_text(encoding='utf-8').strip()
        except OSError as exc:
            fail(f'Не удалось прочитать секрет сессии: {exc}', reason="session_secret_read_failed")
        if len(session_secret) < 32:
            fail('Сохранённый секрет сессии повреждён; восстановите его из резервной копии.', reason="session_secret_invalid")
        os.environ['SESSION_SECRET'] = session_secret

    if not os.environ.get('BOT_SHARED_SECRET'):
        os.environ['BOT_SHARED_SECRET'] = secrets.token_hex(32)


def main() -> None:
    configure_logging()
    try:
        prepare()
    except Exception:
        logger.exception("event=container_start_failed reason=prepare_failed")
        raise
    if len(sys.argv) < 2:
        fail('Не указана команда запуска.', reason="command_missing")
    logger.info("event=container_prepared")
    try:
        os.execvp(sys.argv[1], sys.argv[1:])
    except OSError:
        logger.exception("event=container_start_failed reason=server_exec_failed")
        raise


if __name__ == '__main__':
    main()
