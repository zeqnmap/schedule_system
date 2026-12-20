"""Health, CSRF bootstrap, page redirects, and audit history."""

import os
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .. import database, models
from ..security import csrf_token, require_admin, SESSION_TTL

router = APIRouter()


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
    nonce = request.cookies.get("schedule_csrf", "")
    if len(nonce) != 64 or any(c not in "0123456789abcdef" for c in nonce):
        nonce = secrets.token_hex(32)
        secure = os.getenv("SESSION_COOKIE_SECURE", "0").lower() in {"1", "true", "yes"}
        response.set_cookie("schedule_csrf", nonce, httponly=True, secure=secure, samesite="strict", max_age=SESSION_TTL)
    response.headers["Cache-Control"] = "no-store"
    return {"token": csrf_token(nonce, request.cookies.get("schedule_session", ""))}


@router.get("/", include_in_schema=False)
def home_page():
    return RedirectResponse("/html/index.html")


@router.get("/{page_name}.html", include_in_schema=False)
def legacy_page(page_name: str):
    allowed_pages = {"index", "login", "groups_subjects", "college_catalog", "teachers", "admin", "progress", "users", "algorithm_settings"}
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="Страница не найдена")
    return RedirectResponse(f"/html/{page_name}.html")


@router.get("/audit-logs")
def read_audit_logs(limit: int = 100, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    limit = max(1, min(500, limit))
    rows = db.query(models.AuditLog).order_by(models.AuditLog.id.desc()).limit(limit).all()
    user_ids = {row.user_id for row in rows if row.user_id}
    users = {user.id: user.login for user in db.query(models.User).filter(models.User.id.in_(user_ids)).all()} if user_ids else {}
    return [{"id": row.id, "user": users.get(row.user_id, "система"), "action": row.action, "method": row.method, "path": row.path, "status_code": row.status_code, "entity_type": row.entity_type, "entity_id": row.entity_id, "details": row.details, "created_at": row.created_at} for row in rows]
