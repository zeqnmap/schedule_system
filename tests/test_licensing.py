from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import re
import sqlite3
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
import pytest

from backend.app import licensing
from scripts.license_cabinet import create_app, issue, load_key, main


def test_offline_license_checks_signature_installation_and_expiry(tmp_path):
    key = Ed25519PrivateKey.generate()
    public = licensing.encode(key.public_key().public_bytes_raw())
    start = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    wall = start.timestamp()
    elapsed = 500
    with patch.object(licensing, "time", SimpleNamespace(time=lambda: wall, monotonic=lambda: elapsed)):
        path = tmp_path / "license.db"
        first = licensing.LicenseStore(path, public)
        second = licensing.LicenseStore(tmp_path / "other.db", public)
        installation = first.status()["installation"]
        token, expiry = issue(key, installation, start.date(), start)
        raw, sig = token.split(".")
        replacement = "A" if sig[0] != "A" else "B"
        with pytest.raises(licensing.LicenseError, match="Подпись"):
            first.activate(f"{raw}.{replacement}{sig[1:]}")
        with pytest.raises(licensing.LicenseError, match="другой"):
            second.activate(token)

        assert first.activate(token)["days_remaining"] == 1
        elapsed += expiry - wall - 1
        wall = expiry - 1
        assert first.status()["status"] == "active"
        assert first.status()["days_remaining"] == 1
        wall += 1
        elapsed += 1
        assert first.status()["status"] == "expired"
        wall = start.timestamp()
        rebooted = licensing.LicenseStore(path, public)
        assert rebooted.status()["status"] == "clock_error"

        wall = expiry + 1
        rebooted = licensing.LicenseStore(path, public)
        assert rebooted.status()["status"] == "expired"
        with pytest.raises(licensing.LicenseError, match="просрочена"):
            rebooted.activate(token)
        now = start + timedelta(days=1, hours=1)
        elapsed += now.timestamp() - wall
        wall = now.timestamp()
        renewal, _ = issue(key, installation, now.date() + timedelta(days=30), now)
        assert rebooted.activate(renewal)["status"] == "active"


def test_activation_rejects_bad_codes_and_keeps_the_longest_valid_license(tmp_path):
    key = Ed25519PrivateKey.generate()
    store = licensing.LicenseStore(tmp_path / "license.db", licensing.encode(key.public_key().public_bytes_raw()))
    installation = store.status()["installation"]
    now = datetime.now(timezone.utc)
    short, short_expiry = issue(key, installation, now.date() + timedelta(days=1), now)
    long, long_expiry = issue(key, installation, now.date() + timedelta(days=2), now)
    foreign, _ = issue(Ed25519PrivateKey.generate(), installation, now.date(), now)
    future = now + timedelta(hours=4)
    future_code, _ = issue(key, installation, future.date(), future)
    raw, signature = short.split(".")
    changed = ("A" if raw[0] != "A" else "B") + raw[1:]
    for token in ("", "x" * (licensing.MAX_TOKEN_LENGTH + 1), "invalid", f"{changed}.{signature}", foreign, future_code):
        with pytest.raises(licensing.LicenseError):
            store.activate(token)
    assert store.status()["status"] == "missing"
    assert store.activate(short)["expires"] == short_expiry
    assert store.activate(short)["expires"] == short_expiry
    assert store.activate(long)["expires"] == long_expiry
    with pytest.raises(licensing.LicenseError, match="более поздним"):
        store.activate(short)
    assert store.status()["expires"] == long_expiry


def test_concurrent_activation_keeps_longer_license_and_recovers_from_storage_error(tmp_path):
    key = Ed25519PrivateKey.generate()
    public = licensing.encode(key.public_key().public_bytes_raw())
    directory = tmp_path / "state"
    directory.mkdir()
    path = directory / "license.db"
    store = licensing.LicenseStore(path, public)
    installation = store.status()["installation"]
    now = datetime.now(timezone.utc)
    short, short_expiry = issue(key, installation, now.date() + timedelta(days=1), now)
    long, long_expiry = issue(key, installation, now.date() + timedelta(days=2), now)
    barrier = Barrier(2)

    def activate(token):
        barrier.wait(timeout=5)
        try:
            return licensing.LicenseStore(path, public).activate(token)["expires"]
        except licensing.LicenseError as exc:
            assert "более поздним" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        shorter, longer = pool.map(activate, (short, long))
    assert shorter in {None, short_expiry}
    assert longer == store.status()["expires"] == long_expiry

    moved = directory.rename(tmp_path / "moved")
    with pytest.raises(licensing.LicenseStorageError):
        store.activate(long)
    moved.rename(directory)
    assert store.status()["installation"] == installation
    assert store.status()["expires"] == long_expiry

    path.unlink()
    replacement = store.status()
    assert replacement["status"] == "missing"
    assert replacement["installation"] != installation


def test_running_process_detects_clock_jumps_and_recovers_without_losing_license(tmp_path, monkeypatch):
    wall = 1_800_000_000
    elapsed = 500
    monkeypatch.setattr(licensing, "time", SimpleNamespace(time=lambda: wall, monotonic=lambda: elapsed))
    key = Ed25519PrivateKey.generate()
    public = licensing.encode(key.public_key().public_bytes_raw())
    path = tmp_path / "license.db"
    store = licensing.LicenseStore(path, public)
    installation = store.status()["installation"]
    now = datetime.fromtimestamp(wall, timezone.utc)
    token, expiry = issue(key, installation, now.date(), now)
    store.activate(token)
    wall += 86400
    elapsed += 1
    assert store.status()["status"] == "clock_error"
    with pytest.raises(licensing.LicenseError, match="системное время"):
        store.activate(token)
    wall -= 86400 - 1
    assert store.status()["expires"] == expiry
    assert licensing.LicenseStore(path, public).status()["status"] == "active"
    wall -= 121
    assert store.status()["status"] == "clock_error"
    assert licensing.LicenseStore(path, public).status()["status"] == "clock_error"


def test_cabinet_launch_writes_rotating_password_only_to_private_file(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "issuer"
    monkeypatch.setattr("sys.argv", ["license_cabinet", str(directory), "--port", "18772"])
    servers = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: servers.append((app, options)))
    main()
    path = directory / "issuer.password"
    first = path.read_text().strip()
    main()
    second = path.read_text().strip()
    captured = capsys.readouterr()

    assert len(first) >= 24 and len(second) >= 24 and first != second
    assert path.stat().st_mode & 0o777 == 0o600
    assert all(value not in captured.out + captured.err for value in (first, second))
    app, options = servers[-1]
    assert options == {"host": "127.0.0.1", "port": 18772}
    with TestClient(app, base_url="http://127.0.0.1:18772") as client:
        assert client.get("/", auth=("issuer", first)).status_code == 401
        assert client.get("/", auth=("issuer", second)).status_code == 200


def test_issuer_is_local_authenticated_and_csrf_protected(tmp_path):
    directory = tmp_path / "issuer"
    key = load_key(directory)
    assert (directory / "issuer.key").stat().st_mode & 0o777 == 0o600
    app = create_app(directory, key, "temporary-password", 18770)
    origin = "http://127.0.0.1:18770"
    with TestClient(app, base_url=origin) as client:
        assert client.get("/").status_code == 401
        auth = ("issuer", "temporary-password")
        assert client.get("/", auth=("issuer", "invalid")).status_code == 401
        assert client.get("/", auth=auth, headers={"Host": "invalid.test"}).status_code == 400
        page = client.get("/", auth=auth)
        assert page.headers["referrer-policy"] == "same-origin"
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
        data = {"csrf": csrf, "label": "<Тест>", "installation": "a" * 32,
                "valid_through": (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()}
        assert client.post("/", auth=auth, data=data, headers={"Origin": "http://elsewhere"}).status_code == 403
        assert client.post("/", auth=auth, data=data).status_code == 403
        assert client.post("/", auth=auth, data={k: v for k, v in data.items() if k != "csrf"},
                           headers={"Origin": origin}).status_code == 403
        assert client.post("/", auth=auth, data={**data, "csrf": "wrong"},
                           headers={"Origin": origin}).status_code == 403
        assert client.post("/", data=data, headers={"Origin": origin}).status_code == 401
        today = datetime.now(timezone.utc).date()
        invalid = client.post("/", auth=auth, data={**data, "valid_through": (today - timedelta(days=1)).isoformat()},
                              headers={"Origin": origin})
        assert invalid.status_code == 400
        assert "сегодняшней или будущей по UTC" in invalid.text
        assert 'value="&lt;Тест&gt;"' in invalid.text
        with closing(sqlite3.connect(directory / "issued.sqlite3")) as db:
            assert db.execute("SELECT COUNT(*) FROM issued").fetchone()[0] == 0
        data["valid_through"] = today.isoformat()
        redirect = client.post("/", auth=auth, data=data, headers={"Origin": origin}, follow_redirects=False)
        assert redirect.status_code == 303
        assert redirect.headers["location"] == "/"
        response = client.get("/", auth=auth)
        assert response.status_code == 200
        assert "&lt;Тест&gt;" in response.text
        assert "<Тест>" not in response.text
        assert f"{today + timedelta(days=1)} 00:00 UTC" in response.text
        assert "1 дн." in response.text
        assert "issuer.key" not in response.text
        assert "temporary-password" not in response.text
        assert client.get("/", auth=auth).text.count("aria-label='Код лицензии'") == 1
