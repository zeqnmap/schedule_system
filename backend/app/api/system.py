"""Health, CSRF bootstrap, page redirects, and audit history."""

import hmac
import os
import re
import secrets
from pathlib import Path
from time import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .. import database, models
from ..security import SESSION_TTL, consume_login_attempt, csrf_token, require_admin, security_fingerprint, verify_password

router = APIRouter()
AUDIT_ACCESS_TTL = 10 * 60


class AuditUnlockRequest(BaseModel):
    password: str = Field(max_length=1024)


def _audit_signature(request: Request, user_id: int, expires_at: int) -> str:
    session = request.cookies.get("elunavi_session", "")
    return security_fingerprint(f"audit-view\0{user_id}\0{session}\0{expires_at}")


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(Path(__file__).resolve().parents[3] / "frontend" / "images" / "elunavi-logo.png", media_type="image/png")


@router.get("/health", include_in_schema=False)
def health(db: Session = Depends(database.get_db)):
    try:
        db.execute(text("SELECT 1 FROM users LIMIT 1"))
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="База данных недоступна") from exc
    return {"status": "ok"}


@router.get("/auth/csrf", include_in_schema=False)
def csrf(request: Request, response: Response):
    nonce = request.cookies.get("elunavi_csrf", "")
    if len(nonce) != 64 or any(c not in "0123456789abcdef" for c in nonce):
        nonce = secrets.token_hex(32)
        secure = os.getenv("SESSION_COOKIE_SECURE", "0").lower() in {"1", "true", "yes"}
        response.set_cookie("elunavi_csrf", nonce, httponly=True, secure=secure, samesite="strict", max_age=SESSION_TTL)
    response.headers["Cache-Control"] = "no-store"
    return {"token": csrf_token(nonce, request.cookies.get("elunavi_session", ""))}


@router.get("/", include_in_schema=False)
def home_page():
    return RedirectResponse("/html/index.html")


@router.get("/{page_name}.html", include_in_schema=False)
def legacy_page(page_name: str):
    allowed_pages = {"index", "login", "groups_subjects", "college_catalog", "catalog_import", "audit", "teachers", "admin", "progress", "users", "algorithm_settings"}
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="Страница не найдена")
    return RedirectResponse(f"/html/{page_name}.html")


@router.post("/audit-logs/unlock")
def unlock_audit_logs(
    data: AuditUnlockRequest,
    request: Request,
    response: Response,
    user: models.User = Depends(require_admin),
    db: Session = Depends(database.get_db),
):
    address = request.client.host if request.client else "unknown"
    allowed, retry, _, _ = consume_login_attempt(db, address, user.login, scope="audit")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Слишком много попыток. Повторите позже.",
            headers={"Retry-After": str(retry)},
        )
    if not verify_password(data.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Неверный пароль текущего аккаунта")
    expires_at = int(time()) + AUDIT_ACCESS_TTL
    response.headers["Cache-Control"] = "no-store"
    return {"token": f"{expires_at}.{_audit_signature(request, user.id, expires_at)}"}


@router.get("/audit-logs")
def read_audit_logs(
    request: Request,
    response: Response,
    limit: int = Query(100, ge=1, le=500),
    before_id: int | None = Query(None, ge=1),
    x_audit_access: str = Header(""),
    user: models.User = Depends(require_admin),
    db: Session = Depends(database.get_db),
):
    proof = re.fullmatch(r"([0-9]{1,12})\.([a-f0-9]{64})", x_audit_access)
    if not proof:
        raise HTTPException(status_code=401, detail="Подтвердите пароль для просмотра журнала")
    expires_at = int(proof[1])
    if expires_at <= int(time()) or not hmac.compare_digest(proof[2], _audit_signature(request, user.id, expires_at)):
        raise HTTPException(status_code=401, detail="Подтвердите пароль для просмотра журнала")

    query = db.query(models.AuditLog, models.User.login).outerjoin(models.User, models.AuditLog.user_id == models.User.id)
    if before_id is not None:
        query = query.filter(models.AuditLog.id < before_id)
    rows = query.order_by(models.AuditLog.id.desc()).limit(limit + 1).all()
    page = rows[:limit]
    response.headers["Cache-Control"] = "no-store"
    return {
        "items": [
            {
                "id": row.id, "user": login or "система", "action": row.action, "method": row.method,
                "path": row.path, "status_code": row.status_code, "entity_type": row.entity_type,
                "entity_id": row.entity_id, "details": row.details, "created_at": row.created_at,
            }
            for row, login in page
        ],
        "next_before_id": page[-1][0].id if len(rows) > limit else None,
    }
