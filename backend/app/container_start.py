"""Prepare the database and persistent secrets, then start the server."""

from __future__ import annotations

import os
from pathlib import Path
import secrets
import sqlite3
import sys


def fail(message: str) -> None:
    raise SystemExit(f"elunavi: {message}")


def prepare(data: Path = Path('/app/data')) -> None:
    db_path = data / 'schedule.db'
    if not db_path.is_file():
        if os.environ.get('ELUNAVI_DEMO') != 'true' or db_path.exists() or db_path.is_symlink():
            fail('База data/schedule.db не найдена. Поместите подготовленную базу в папку data.')
        if not os.environ.get('ADMIN_PASSWORD'):
            fail('Для первого запуска демо задайте ADMIN_PASSWORD в .env.')
        from .demo_data import create_demo_database

        create_demo_database(db_path)
    try:
        with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True) as db:
            user_count = db.execute('SELECT count(*) FROM users').fetchone()[0]
            has_mfa_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_mfa'").fetchone()
            has_mfa = bool(has_mfa_table and db.execute(
                'SELECT 1 FROM user_mfa WHERE secret_encrypted IS NOT NULL LIMIT 1'
            ).fetchone())
    except sqlite3.Error as exc:
        fail(f'Не удалось прочитать базу: {exc}')

    secret_path = data / '.elunavi-session-secret'
    if not os.environ.get('SESSION_SECRET'):
        if not secret_path.exists():
            if has_mfa:
                fail('В базе включена 2FA: укажите прежний SESSION_SECRET в .env.')
            try:
                fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as file:
                    file.write(secrets.token_hex(32))
            except FileExistsError:
                pass
            except OSError as exc:
                fail(f'Не удалось сохранить секрет в data: {exc}')
        try:
            session_secret = secret_path.read_text(encoding='utf-8').strip()
        except OSError as exc:
            fail(f'Не удалось прочитать секрет сессии: {exc}')
        if len(session_secret) < 32:
            fail('Сохранённый секрет сессии повреждён; восстановите его из резервной копии.')
        os.environ['SESSION_SECRET'] = session_secret

    if not os.environ.get('ADMIN_PASSWORD'):
        if not user_count:
            fail('В базе нет пользователей: задайте ADMIN_PASSWORD в .env для первого входа.')
        os.environ['ADMIN_PASSWORD'] = secrets.token_hex(32)
    if not os.environ.get('BOT_SHARED_SECRET'):
        os.environ['BOT_SHARED_SECRET'] = secrets.token_hex(32)


def main() -> None:
    prepare()
    if len(sys.argv) < 2:
        fail('Не указана команда запуска.')
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == '__main__':
    main()
