from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
import sqlite3

import pytest

from backend.app.services.database_backup import backup_if_due


def test_backup_keeps_committed_rows_and_uses_minsk_date(tmp_path):
    source = tmp_path / 'schedule.db'
    now = datetime(2026, 12, 16, 22, 30, tzinfo=timezone.utc)
    with closing(sqlite3.connect(source)) as live:
        live.execute('PRAGMA journal_mode=WAL')
        live.execute('CREATE TABLE lessons (id INTEGER PRIMARY KEY)')
        live.execute('INSERT INTO lessons VALUES (1)')
        live.commit()
        live.execute('INSERT INTO lessons VALUES (2)')

        snapshot = backup_if_due(source, now=now)

    assert snapshot == tmp_path / 'backups' / 'schedule_17-12-2026.db'
    assert snapshot.stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(snapshot)) as restored:
        assert restored.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        assert restored.execute('SELECT id FROM lessons').fetchall() == [(1,)]


def test_backup_waits_three_days_and_preserves_previous_copy(tmp_path):
    source = tmp_path / 'elunavi.db'
    now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    with closing(sqlite3.connect(source)) as live:
        live.execute('CREATE TABLE lessons (id INTEGER PRIMARY KEY)')
        live.commit()
        first = backup_if_due(source, now=now)
        os.utime(first, (now.timestamp(), now.timestamp()))
        first_contents = first.read_bytes()

        live.execute('INSERT INTO lessons VALUES (1)')
        live.commit()
        assert backup_if_due(source, now=now + timedelta(days=3, seconds=-1)) is None
        second = backup_if_due(source, now=now + timedelta(days=3))

    assert second == tmp_path / 'backups' / 'elunavi_20-12-2026.db'
    assert first.read_bytes() == first_contents
    with closing(sqlite3.connect(second)) as restored:
        assert restored.execute('SELECT id FROM lessons').fetchall() == [(1,)]


def test_failed_backup_is_not_published_and_can_be_retried(tmp_path):
    source = tmp_path / 'schedule.db'
    source.write_text('broken database')

    with pytest.raises(sqlite3.DatabaseError):
        backup_if_due(source)

    folder = tmp_path / 'backups'
    assert not list(folder.glob('*.db'))
    assert not list(folder.glob('.copy-*'))
    source.unlink()
    with closing(sqlite3.connect(source)) as live:
        live.execute('CREATE TABLE lessons (id INTEGER PRIMARY KEY)')
    assert backup_if_due(source).is_file()
