import os
import sqlite3

import pytest

from backend.app import container_start


def make_db(path, mfa=False):
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE users (id INTEGER PRIMARY KEY)')
        db.execute('INSERT INTO users VALUES (1)')
        db.execute('CREATE TABLE user_mfa (secret_encrypted TEXT)')
        if mfa:
            db.execute("INSERT INTO user_mfa VALUES ('encrypted')")


def test_secret_is_persistent_and_private(tmp_path, monkeypatch):
    make_db(tmp_path / 'schedule.db')
    for key in ('SESSION_SECRET', 'ADMIN_PASSWORD', 'BOT_SHARED_SECRET'):
        monkeypatch.delenv(key, raising=False)
    container_start.prepare(tmp_path)
    secret = (tmp_path / '.elunavi-session-secret').read_text()
    assert len(secret) >= 32
    assert (tmp_path / '.elunavi-session-secret').stat().st_mode & 0o777 == 0o600
    monkeypatch.delenv('SESSION_SECRET')
    container_start.prepare(tmp_path)
    assert os.environ['SESSION_SECRET'] == secret


def test_mfa_requires_existing_secret(tmp_path, monkeypatch):
    make_db(tmp_path / 'schedule.db', mfa=True)
    monkeypatch.delenv('SESSION_SECRET', raising=False)
    with pytest.raises(SystemExit, match='SESSION_SECRET'):
        container_start.prepare(tmp_path)
    assert not (tmp_path / '.elunavi-session-secret').exists()


def test_missing_database_does_not_create_one(tmp_path):
    with pytest.raises(SystemExit, match='schedule.db'):
        container_start.prepare(tmp_path)
    assert not list(tmp_path.iterdir())
