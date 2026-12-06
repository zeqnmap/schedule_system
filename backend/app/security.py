"""Session authentication and application role rules."""

import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from . import database, models

SESSION_TTL = 60 * 60 * 12
SESSION_SECRET = "change-this-session-secret"
OWNER_ROLE = "owner"
ADMIN_ROLE = "admin"
USER_ROLE = "user"
_LOGIN_FAILURES: dict[str, deque[float]] = defaultdict(deque)
LOGIN_WINDOW = 15 * 60
LOGIN_LIMIT = 8


def login_allowed(login: str) -> bool:
    now = time.time()
    failures = _LOGIN_FAILURES[login.casefold()]
    while failures and now - failures[0] > LOGIN_WINDOW:
        failures.popleft()
    return len(failures) < LOGIN_LIMIT


def register_login_failure(login: str) -> None:
    _LOGIN_FAILURES[login.casefold()].append(time.time())


def clear_login_failures(login: str) -> None:
    _LOGIN_FAILURES.pop(login.casefold(), None)


def configure(secret: str) -> None:
    global SESSION_SECRET
    SESSION_SECRET = secret


def csrf_token(nonce: str, session: str) -> str:
    message = f"csrf\0{nonce}\0{session}".encode()
    return hmac.new(SESSION_SECRET.encode(), message, hashlib.sha256).hexdigest()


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
