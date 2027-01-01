from contextlib import closing
import sqlite3

import pytest

from backend.app import initialize, migrations
from backend.app.security import verify_password


def test_initialize_creates_a_current_database_with_only_the_first_owner(tmp_path):
    target = tmp_path / "schedule.db"
    initialize.initialize(target, "  installer  ", "initial-owner-password")

    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT max(version) FROM schema_migrations").fetchone() == (migrations.CURRENT_REVISION,)
        owner, password_hash, role = db.execute("SELECT login, password_hash, role FROM users").fetchone()
        assert (owner, role) == ("installer", "owner")
        assert verify_password("initial-owner-password", password_hash)
        for table in ("academic_years", "groups", "rooms", "teachers", "subjects", "course_plans", "schedule_entries"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)

    assert target.stat().st_mode & 0o777 == 0o600
    original = target.read_bytes()
    with pytest.raises(FileExistsError, match="уже существует"):
        initialize.initialize(target, "different-owner", "different-password")
    assert target.read_bytes() == original
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("name,password", [("owner", ""), ("owner", " CHANGE_ME "), (" ", "valid-password")])
def test_invalid_credentials_do_not_publish_database(tmp_path, name, password):
    with pytest.raises(RuntimeError, match="ADMIN_"):
        initialize.initialize(tmp_path / "schedule.db", name, password)
    assert not list(tmp_path.iterdir())


def test_initialization_never_replaces_existing_paths(tmp_path):
    target = tmp_path / "schedule.db"
    target.touch()
    with pytest.raises(FileExistsError):
        initialize.initialize(target, "owner", "valid-password")
    assert target.read_bytes() == b""

    target.unlink()
    destination = tmp_path / "another.db"
    target.symlink_to(destination)
    with pytest.raises(FileExistsError):
        initialize.initialize(target, "owner", "valid-password")
    assert target.is_symlink() and not destination.exists()


def test_missing_database_with_existing_journal_is_refused(tmp_path):
    journal = tmp_path / "schedule.db-wal"
    journal.write_bytes(b"existing journal")
    with pytest.raises(FileExistsError, match="журнал SQLite"):
        initialize.initialize(tmp_path / "schedule.db", "owner", "valid-password")
    assert list(tmp_path.iterdir()) == [journal]


def test_concurrent_publication_preserves_the_other_database(tmp_path, monkeypatch):
    target = tmp_path / "schedule.db"

    def concurrent_installation(source, destination):
        destination.write_bytes(b"existing installation")
        raise FileExistsError

    monkeypatch.setattr(initialize.os, "link", concurrent_installation)
    with pytest.raises(FileExistsError, match="во время установки"):
        initialize.initialize(target, "owner", "valid-password")
    assert target.read_bytes() == b"existing installation"
    assert list(tmp_path.iterdir()) == [target]
