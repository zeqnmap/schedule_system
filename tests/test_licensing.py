from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
import pytest

from backend.app import licensing
from scripts.license_cabinet import create_app, issue, load_key


def test_offline_license_checks_signature_installation_and_expiry(tmp_path):
    key = Ed25519PrivateKey.generate()
    public = licensing.encode(key.public_key().public_bytes_raw())
    start = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    with patch.object(licensing.time, "time", return_value=start.timestamp()) as clock:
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
        clock.return_value = expiry
        assert first.status()["status"] == "expired"
        clock.return_value = start.timestamp()
        rebooted = licensing.LicenseStore(path, public)
        assert rebooted.status()["status"] == "clock_error"

        clock.return_value = expiry + 1
        with pytest.raises(licensing.LicenseError, match="просрочена"):
            rebooted.activate(token)
        now = start + timedelta(days=1, hours=1)
        clock.return_value = now.timestamp()
        renewal, _ = issue(key, installation, now.date() + timedelta(days=30), now)
        assert rebooted.activate(renewal)["status"] == "active"


def test_issuer_is_local_authenticated_and_csrf_protected(tmp_path):
    directory = tmp_path / "issuer"
    key = load_key(directory)
    assert (directory / "issuer.key").stat().st_mode & 0o777 == 0o600
    app = create_app(directory, key, "temporary-password", 18770)
    origin = "http://127.0.0.1:18770"
    with TestClient(app, base_url=origin) as client:
        assert client.get("/").status_code == 401
        auth = ("issuer", "temporary-password")
        page = client.get("/", auth=auth)
        assert page.headers["referrer-policy"] == "same-origin"
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
        data = {"csrf": csrf, "label": "<Тест>", "installation": "a" * 32,
                "valid_through": (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()}
        assert client.post("/", auth=auth, data=data, headers={"Origin": "http://elsewhere"}).status_code == 403
        assert client.post("/", auth=auth, data={**data, "csrf": "wrong"},
                           headers={"Origin": origin}).status_code == 403
        response = client.post("/", auth=auth, data=data, headers={"Origin": origin})
        assert response.status_code == 200
        assert "&lt;Тест&gt;" in response.text
        assert "issuer.key" not in response.text
