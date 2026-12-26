"""Offline license verification and per-installation state."""

from base64 import b64decode, urlsafe_b64encode
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

INSTALLATION_ID = re.compile(r"[0-9a-f]{32}")
MAX_TOKEN_LENGTH = 2048
CLOCK_TOLERANCE = 120
SIGNATURE_CONTEXT = b"ELUNAVI offline license v1\0"


def encode(value: bytes) -> str:
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def decode(value: str) -> bytes:
    if re.fullmatch(r"[A-Za-z0-9_-]+", value) is None:
        raise ValueError("Invalid license encoding")
    raw = b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if encode(raw) != value:
        raise ValueError("Invalid license encoding")
    return raw


class LicenseError(ValueError):
    pass


class LicenseStorageError(RuntimeError):
    def __init__(self):
        super().__init__("Хранилище лицензии недоступно. Проверьте каталог данных или восстановите резервную копию.")


class LicenseStore:
    def __init__(self, path: Path, public_key: str):
        self.path = path
        self.key = Ed25519PublicKey.from_public_bytes(decode(public_key))
        self.start_wall = time.time()
        self.start_monotonic = time.monotonic()

    def _claims(self, token: str, installation: str) -> dict:
        if len(token) > MAX_TOKEN_LENGTH:
            raise LicenseError("Лицензия слишком длинная.")
        try:
            raw, signature = map(decode, token.split("."))
            self.key.verify(signature, SIGNATURE_CONTEXT + raw)
            claims = json.loads(raw)
            if not isinstance(claims, dict) or set(claims) != {"installation", "issued", "expires"}:
                raise ValueError
            issued, expires = claims["issued"], claims["expires"]
            if type(issued) is not int or type(expires) is not int or not 0 < issued < expires <= 253402300799:
                raise ValueError
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise LicenseError("Подпись или формат лицензии недействительны.") from exc
        if claims["installation"] != installation:
            raise LicenseError("Лицензия выдана для другой установки.")
        return claims

    @contextmanager
    def _state(self):
        try:
            self.path.touch(mode=0o600, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS license_state (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        installation TEXT NOT NULL, last_seen INTEGER NOT NULL, token TEXT
                    )
                """)
                db.execute(
                    "INSERT OR IGNORE INTO license_state VALUES (1, ?, 0, NULL)", (uuid4().hex,)
                )
                installation, last_seen, token = db.execute(
                    "SELECT installation, last_seen, token FROM license_state WHERE singleton = 1"
                ).fetchone()
                if (not isinstance(installation, str) or not INSTALLATION_ID.fullmatch(installation)
                        or type(last_seen) is not int or last_seen < 0
                        or (token is not None and not isinstance(token, str))):
                    raise LicenseStorageError()
                wall = time.time()
                elapsed_clock = self.start_wall + time.monotonic() - self.start_monotonic
                clock_error = (
                    abs(wall - elapsed_clock) > CLOCK_TOLERANCE or wall + CLOCK_TOLERANCE < last_seen
                )
                # Persist only the process clock if wall time has jumped.
                now = max(last_seen, int(elapsed_clock), int(wall) if not clock_error else 0)
                db.execute("UPDATE license_state SET last_seen = ? WHERE singleton = 1", (now,))
                yield db, installation, token, now, clock_error
        except (OSError, sqlite3.Error) as exc:
            raise LicenseStorageError() from exc

    def _report(self, installation, token, now, clock_error):
        status, expires = "missing", None
        if token:
            try:
                claims = self._claims(token, installation)
                expires = claims["expires"]
                if claims["issued"] > now + CLOCK_TOLERANCE:
                    status = "invalid"
                else:
                    status = "active" if now < expires else "expired"
            except LicenseError:
                status = "invalid"
        if clock_error:
            status = "clock_error"
        return {"status": status, "installation": installation, "expires": expires,
                "days_remaining": max(0, (expires - now + 86399) // 86400) if expires else 0}

    def status(self):
        with self._state() as (_, installation, token, now, clock_error):
            return self._report(installation, token, now, clock_error)

    def activate(self, token: str):
        with self._state() as (db, installation, current, now, clock_error):
            if clock_error:
                raise LicenseError("Проверьте системное время сервера.")
            claims = self._claims(token, installation)
            if claims["issued"] > now + CLOCK_TOLERANCE or claims["expires"] <= now:
                raise LicenseError("Лицензия просрочена или время сервера неверно.")
            current_state = self._report(installation, current, now, False)
            if current_state["status"] == "active" and claims["expires"] < current_state["expires"]:
                raise LicenseError("Уже установлена лицензия с более поздним сроком.")
            db.execute("UPDATE license_state SET token = ? WHERE singleton = 1", (token,))
            return self._report(installation, token, now, False)


def store_from_environment() -> LicenseStore | None:
    public_key = os.getenv("ELUNAVI_PRODUCT_PUBLIC_KEY")
    if not public_key:
        return None
    directory = Path(os.getenv("ELUNAVI_LICENSE_DIR", "/app/data"))
    return LicenseStore(directory / "elunavi-license.sqlite3", public_key)
