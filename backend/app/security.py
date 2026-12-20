"""Session authentication and application role rules."""

import hashlib
import hmac
import base64
import secrets
import time

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import case
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from cryptography.fernet import Fernet
import pyotp

from . import database, models

SESSION_TTL = 60 * 60 * 12
SESSION_SECRET = "change-this-session-secret"
OWNER_ROLE = "owner"
ADMIN_ROLE = "admin"
USER_ROLE = "user"
LOGIN_WINDOW = 15 * 60
LOGIN_IP_LIMIT = 30
LOGIN_PAIR_LIMIT = 8


def security_fingerprint(value: str) -> str:
    return hmac.new(SESSION_SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()


def consume_login_attempt(db: Session, address: str, login: str, *, scope: str = "login") -> tuple[bool, int, str, bool]:
    """Atomically count password attempts across workers within a named scope."""
    now = int(time.time())
    bucket_start = now - now % LOGIN_WINDOW
    address_key = security_fingerprint(f"{scope}-ip\0{address}")
    pair_key = security_fingerprint(f"{scope}-pair\0{address}\0{login.casefold()}")
    if secrets.randbelow(100) == 0:
        db.query(models.LoginRateLimit).filter(models.LoginRateLimit.window_start < bucket_start - 86400).delete(synchronize_session=False)
    counts = []
    for key in (address_key, pair_key):
        stmt = sqlite_insert(models.LoginRateLimit).values(bucket_key=key, window_start=bucket_start, attempts=1)
        stmt = stmt.on_conflict_do_update(
            index_elements=[models.LoginRateLimit.bucket_key],
            set_={"window_start": bucket_start,
                  "attempts": case((models.LoginRateLimit.window_start == bucket_start,
                                    models.LoginRateLimit.attempts + 1), else_=1)},
        ).returning(models.LoginRateLimit.attempts)
        counts.append(db.execute(stmt).scalar_one())
    db.commit()
    allowed = counts[0] <= LOGIN_IP_LIMIT and counts[1] <= LOGIN_PAIR_LIMIT
    first_block = counts[0] == LOGIN_IP_LIMIT + 1 or counts[1] == LOGIN_PAIR_LIMIT + 1
    return allowed, LOGIN_WINDOW - (now - bucket_start), address_key, first_block


def configure(secret: str) -> None:
    global SESSION_SECRET
    SESSION_SECRET = secret


def csrf_token(nonce: str, session: str) -> str:
    message = f"csrf\0{nonce}\0{session}".encode()
    return hmac.new(SESSION_SECRET.encode(), message, hashlib.sha256).hexdigest()


def mfa_cipher() -> Fernet:
    key = hmac.new(SESSION_SECRET.encode(), b"elunavi-mfa-encryption-v1", hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def mfa_counter(secret: str, code: str | None, last_counter: int | None = None) -> int | None:
    if not code or len(code) != 6 or not all(c in "0123456789" for c in code):
        return None
    now_counter = int(time.time()) // 30
    totp = pyotp.TOTP(secret)
    for counter in (now_counter, now_counter - 1, now_counter + 1):
        if (last_counter is None or counter > last_counter) and hmac.compare_digest(totp.at(counter * 30), code):
            return counter
    return None


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 210_000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, expected = stored_hash.split("$", 1)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 210_000).hex()
        return hmac.compare_digest(actual, expected)
    except ValueError:
        return False


def make_session(user_id: int, db: Session) -> str:
    token = secrets.token_hex(32)
    db.query(models.UserSession).filter(models.UserSession.expires_at <= int(time.time())).delete(synchronize_session=False)
    db.add(models.UserSession(token_hash=hashlib.sha256(token.encode("ascii")).hexdigest(),
                              user_id=user_id, expires_at=int(time.time()) + SESSION_TTL))
    return token


def revoke_session(token: str, db: Session) -> None:
    if len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
        return
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    db.query(models.UserSession).filter_by(token_hash=digest).delete(synchronize_session=False)


def revoke_user_sessions(user_id: int, db: Session) -> None:
    db.query(models.UserSession).filter_by(user_id=user_id).delete(synchronize_session=False)


def current_user(request: Request, db: Session) -> models.User:
    token = request.cookies.get("schedule_session", "")
    if len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    user = (db.query(models.User).join(models.UserSession, models.User.id == models.UserSession.user_id)
            .filter(models.UserSession.token_hash == digest, models.UserSession.expires_at > int(time.time()),
                    models.User.is_active.is_(True)).first())
    if not user:
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    return user


def require_user(request: Request, db: Session = Depends(database.get_db)):
    return current_user(request, db)


def user_role(user: models.User) -> str:
    role = (user.role or "").strip().lower()
    return role if role in {OWNER_ROLE, ADMIN_ROLE, USER_ROLE} else (OWNER_ROLE if user.is_admin else USER_ROLE)


def can_manage_schedule(user: models.User) -> bool:
    return user_role(user) in {OWNER_ROLE, ADMIN_ROLE}


def is_owner(user: models.User) -> bool:
    return user_role(user) == OWNER_ROLE


def require_admin(request: Request, db: Session = Depends(database.get_db)):
    user = current_user(request, db)
    if not can_manage_schedule(user):
        raise HTTPException(status_code=403, detail="Нужны права администратора")
    return user


def require_owner(request: Request, db: Session = Depends(database.get_db)):
    user = current_user(request, db)
    if not is_owner(user):
        raise HTTPException(status_code=403, detail="Управление аккаунтами доступно только владельцу")
    return user
