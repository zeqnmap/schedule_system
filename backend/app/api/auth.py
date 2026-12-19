"""Authentication and account management endpoints."""

from typing import List
from datetime import datetime, timezone
import logging
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session
from sqlalchemy import or_
import pyotp
from cryptography.fernet import InvalidToken

from .. import database, models, schemas
from ..security import (
    SESSION_TTL,
    hash_password,
    is_owner,
    make_session,
    require_owner,
    require_user,
    user_role,
    verify_password,
    consume_login_attempt,
    security_fingerprint,
    mfa_cipher,
    mfa_counter,
    revoke_session,
    revoke_user_sessions,
    current_user,
)

router = APIRouter()
logger = logging.getLogger(__name__)
_DUMMY_PASSWORD_HASH = hash_password("elunavi-dummy-password")


def _client_address(request: Request) -> str:
    # Uvicorn may resolve trusted proxy headers; do not read client-provided XFF here.
    return request.client.host if request.client else "unknown"


def _limit(request: Request, login: str, db: Session) -> str:
    allowed, retry, address_hash, first_block = consume_login_attempt(db, _client_address(request), login)
    if not allowed:
        if first_block:
            db.add(models.AuditLog(user_id=None, action="login_throttled", method="POST", path=request.url.path,
                                   status_code=429, details=f"source={address_hash}",
                                   created_at=datetime.now(timezone.utc).replace(tzinfo=None)))
            db.commit()
            logger.warning("event=auth_rate_limited status=429")
        raise HTTPException(status_code=429, detail="Слишком много попыток. Повторите позже.", headers={"Retry-After": str(retry)})
    return address_hash


def _record_failure(db: Session, login: str, address_hash: str, action: str = "login_failed", path: str = "/auth/login") -> None:
    db.add(models.AuditLog(user_id=None, action=action, method="POST", path=path, status_code=401,
                           details=f"source={address_hash}; account={security_fingerprint('account' + login.casefold())}",
                           created_at=datetime.now(timezone.utc).replace(tzinfo=None)))
    db.commit()


def _check_mfa(db: Session, user_id: int, code: str | None) -> bool:
    record = db.get(models.UserMFA, user_id)
    if not record or not record.secret_encrypted:
        return True
    if not code:
        return False
    try:
        secret = mfa_cipher().decrypt(record.secret_encrypted.encode()).decode()
        counter = mfa_counter(secret, code, record.last_counter)
    except (InvalidToken, ValueError, UnicodeError):
        return False
    if counter is None:
        return False
    updated = (db.query(models.UserMFA).filter(models.UserMFA.user_id == user_id,
               models.UserMFA.secret_encrypted == record.secret_encrypted,
               or_(models.UserMFA.last_counter.is_(None), models.UserMFA.last_counter < counter))
               .update({models.UserMFA.last_counter: counter}, synchronize_session=False))
    return updated == 1


@router.post("/auth/login")
def login(data: schemas.LoginRequest, request: Request, response: Response, db: Session = Depends(database.get_db)):
    login_name = data.login.strip()
    address_hash = _limit(request, login_name, db)
    user = db.query(models.User).filter_by(login=login_name, is_active=True).first()
    password_ok = verify_password(data.password, user.password_hash if user else _DUMMY_PASSWORD_HASH)
    if not user or not password_ok:
        _record_failure(db, login_name, address_hash)
        raise HTTPException(status_code=401, detail="Неверные данные для входа")
    # Lock and recheck credentials so a concurrent password change or block
    # cannot create a new session using the previous password.
    locked = db.query(models.User).filter_by(id=user.id, password_hash=user.password_hash, is_active=True).update(
        {models.User.password_hash: models.User.password_hash}, synchronize_session=False
    )
    if not locked:
        db.rollback()
        _record_failure(db, login_name, address_hash)
        raise HTTPException(status_code=401, detail="Неверные данные для входа")
    if not _check_mfa(db, user.id, data.code):
        if not data.code:
            db.rollback()
            raise HTTPException(
                status_code=401,
                detail="Неверные данные для входа",
                headers={"X-Login-Step": "verification", "Cache-Control": "no-store"},
            )
        _record_failure(db, login_name, address_hash)
        raise HTTPException(status_code=401, detail="Неверные данные для входа")
    token = make_session(user.id, db)
    db.add(models.AuditLog(user_id=user.id, action="login_success", method="POST", path="/auth/login",
                           status_code=200, details=f"source={address_hash}",
                           created_at=datetime.now(timezone.utc).replace(tzinfo=None)))
    db.commit()
    secure = __import__("os").getenv("SESSION_COOKIE_SECURE", "0").lower() in {"1", "true", "yes"}
    response.set_cookie("schedule_session", token, httponly=True, secure=secure, samesite="lax", max_age=SESSION_TTL)
    return {"login": user.login, "role": user_role(user), "is_admin": is_owner(user)}


@router.post("/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(database.get_db)):
    revoke_session(request.cookies.get("schedule_session", ""), db)
    db.commit()
    response.delete_cookie("schedule_session")
    return {"ok": True}


@router.get("/auth/me")
def me(user: models.User = Depends(require_user)):
    return {"id": user.id, "login": user.login, "role": user_role(user), "is_admin": is_owner(user), "is_active": user.is_active}


@router.get("/auth/mfa/status")
def mfa_status(response: Response, user: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    response.headers["Cache-Control"] = "no-store"
    record = db.get(models.UserMFA, user.id)
    return {"enabled": bool(record and record.secret_encrypted)}


def require_mfa_enrollment_enabled() -> None:
    if os.getenv("MFA_ENROLLMENT_ENABLED", "0") != "1":
        raise HTTPException(status_code=403, detail="Подключение двухфакторной защиты временно отключено")


@router.post("/auth/mfa/setup", dependencies=[Depends(require_mfa_enrollment_enabled)])
def mfa_setup(data: schemas.MFASetupRequest, request: Request, response: Response,
              user: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    address_hash = _limit(request, user.login, db)
    if not verify_password(data.password, user.password_hash):
        _record_failure(db, user.login, address_hash, "mfa_setup_failed", request.url.path)
        raise HTTPException(status_code=401, detail="Неверные данные")
    # Serialize MFA changes with password changes, blocking, and login.
    locked = db.query(models.User).filter_by(id=user.id, password_hash=user.password_hash, is_active=True).update(
        {models.User.password_hash: models.User.password_hash}, synchronize_session=False)
    if not locked:
        db.rollback()
        raise HTTPException(status_code=401, detail="Неверные данные")
    current_user(request, db)
    record = db.get(models.UserMFA, user.id)
    if record and record.secret_encrypted:
        raise HTTPException(status_code=409, detail="Двухфакторная защита уже включена")
    if not record:
        record = models.UserMFA(user_id=user.id)
        db.add(record)
    secret = pyotp.random_base32()
    record.pending_encrypted = mfa_cipher().encrypt(secret.encode()).decode()
    record.pending_expires = int(time.time()) + 600
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"secret": secret, "expires_in": 600}


@router.post("/auth/mfa/confirm", dependencies=[Depends(require_mfa_enrollment_enabled)])
def mfa_confirm(data: schemas.MFACodeRequest, request: Request,
                user: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    address_hash = _limit(request, user.login, db)
    locked = db.query(models.User).filter_by(id=user.id, is_active=True).update(
        {models.User.password_hash: models.User.password_hash}, synchronize_session=False)
    if not locked:
        db.rollback()
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    current_user(request, db)
    record = db.get(models.UserMFA, user.id)
    try:
        valid = record and not record.secret_encrypted and record.pending_encrypted and record.pending_expires and record.pending_expires > int(time.time())
        secret = mfa_cipher().decrypt(record.pending_encrypted.encode()).decode() if valid else ""
        counter = mfa_counter(secret, data.code) if valid else None
    except (InvalidToken, ValueError, UnicodeError):
        counter = None
    if counter is None:
        _record_failure(db, user.login, address_hash, "mfa_confirm_failed", request.url.path)
        raise HTTPException(status_code=401, detail="Неверный или устаревший код")
    record.secret_encrypted = record.pending_encrypted
    record.pending_encrypted = None
    record.pending_expires = None
    record.last_counter = counter
    revoke_user_sessions(user.id, db)
    db.commit()
    return {"enabled": True}


@router.post("/auth/mfa/disable")
def mfa_disable(data: schemas.MFADisableRequest, request: Request,
                user: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    address_hash = _limit(request, user.login, db)
    if not verify_password(data.password, user.password_hash):
        _record_failure(db, user.login, address_hash, "mfa_disable_failed", request.url.path)
        raise HTTPException(status_code=401, detail="Неверные данные")
    locked = db.query(models.User).filter_by(id=user.id, password_hash=user.password_hash, is_active=True).update(
        {models.User.password_hash: models.User.password_hash}, synchronize_session=False)
    if locked:
        current_user(request, db)
    record = db.get(models.UserMFA, user.id)
    if not locked or not record or not record.secret_encrypted or not _check_mfa(db, user.id, data.code):
        _record_failure(db, user.login, address_hash, "mfa_disable_failed", request.url.path)
        raise HTTPException(status_code=401, detail="Неверные данные")
    db.delete(record)
    revoke_user_sessions(user.id, db)
    db.commit()
    return {"enabled": False}


@router.get("/users/", response_model=List[schemas.UserOut])
def read_users(_: models.User = Depends(require_owner), db: Session = Depends(database.get_db)):
    return db.query(models.User).order_by(models.User.login).all()


@router.post("/users/", response_model=schemas.UserOut)
def create_user(data: schemas.UserCreate, _: models.User = Depends(require_owner), db: Session = Depends(database.get_db)):
    login_name = data.login.strip()
    if not login_name or not data.password:
        raise HTTPException(status_code=400, detail="Логин и пароль обязательны")
    if len(data.password) < 8:
        raise HTTPException(status_code=400, detail="Пароль должен содержать минимум 8 символов")
    if db.query(models.User).filter_by(login=login_name).first():
        raise HTTPException(status_code=409, detail="Такой логин уже существует")
    user = models.User(login=login_name, password_hash=hash_password(data.password), role=data.role, is_admin=False)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@router.delete("/users/{user_id}")
def delete_user(user_id: int, current: models.User = Depends(require_owner), db: Session = Depends(database.get_db)):
    if user_id == current.id:
        raise HTTPException(status_code=400, detail="Нельзя удалить текущего владельца")
    user = db.query(models.User).filter_by(id=user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Аккаунт не найден")
    if is_owner(user):
        raise HTTPException(status_code=400, detail="Владельца нельзя удалить")
    revoke_user_sessions(user.id, db)
    db.query(models.UserMFA).filter_by(user_id=user.id).delete(synchronize_session=False)
    db.delete(user)
    db.commit()
    return {"ok": True}


@router.put("/users/{user_id}", response_model=schemas.UserOut)
def update_user(user_id: int, data: schemas.UserUpdate, current: models.User = Depends(require_owner), db: Session = Depends(database.get_db)):
    user = db.query(models.User).filter_by(id=user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    if user.id == current.id and data.is_active is False:
        raise HTTPException(status_code=400, detail="Нельзя отключить собственный аккаунт")
    if is_owner(user) and user.id != current.id:
        raise HTTPException(status_code=400, detail="Нельзя изменять другого владельца")
    if data.password:
        if len(data.password) < 8:
            raise HTTPException(status_code=400, detail="Пароль должен содержать минимум 8 символов")
        user.password_hash = hash_password(data.password)
        revoke_user_sessions(user.id, db)
        record = db.get(models.UserMFA, user.id)
        if record:
            record.pending_encrypted = None
            record.pending_expires = None
    if data.is_active is not None:
        user.is_active = data.is_active
        if not data.is_active:
            revoke_user_sessions(user.id, db)
    if data.role is not None:
        user.role = data.role
        user.is_admin = False
    db.commit()
    db.refresh(user)
    return user
