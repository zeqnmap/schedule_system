"""Session, CSRF, audit, and browser security middleware."""

import hmac
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response

from . import database
from .security import can_manage_schedule, csrf_token, current_user, is_owner
from .services.audit import record_request_audit

async def protect_site(request: Request, call_next):
    public_paths = {"/login.html", "/html/login.html", "/auth/login", "/auth/csrf", "/health", "/docs", "/openapi.json", "/redoc", "/favicon.ico"}
    public_asset = request.url.path.endswith((".js", ".css"))
    audit_user_id = None
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        source = request.headers.get("origin") or request.headers.get("referer")
        if source:
            try:
                parsed = urlsplit(source)
                source_port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme)
                request_port = request.url.port or {"http": 80, "https": 443}.get(request.url.scheme)
                if (parsed.scheme, parsed.hostname, source_port) != (request.url.scheme, request.url.hostname, request_port):
                    raise ValueError
                if parsed.username is not None or parsed.password is not None:
                    raise ValueError
            except ValueError:
                return Response(content='{"detail":"Недопустимый источник запроса"}', status_code=403, media_type="application/json")
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return Response(content='{"detail":"Недопустимый источник запроса"}', status_code=403, media_type="application/json")
        nonce = request.cookies.get("schedule_csrf", "")
        token = request.headers.get("x-csrf-token", "")
        if (len(nonce) != 64 or any(c not in "0123456789abcdef" for c in nonce)
                or len(token) != 64 or any(c not in "0123456789abcdef" for c in token)
                or not hmac.compare_digest(token, csrf_token(nonce, request.cookies.get("schedule_session", "")))):
            return Response(content='{"detail":"Неверный или отсутствующий CSRF-токен"}', status_code=403, media_type="application/json")
    if request.url.path not in public_paths and not public_asset and not request.url.path.startswith(("/docs/", "/redoc/")):
        db = database.SessionLocal()
        try:
            user = current_user(request, db)
            audit_user_id = user.id
            admin_pages = {
                "/teachers.html", "/groups_subjects.html", "/admin.html", "/progress.html", "/users.html", "/algorithm_settings.html",
                "/vedomost.html", "/html/teachers.html", "/html/groups_subjects.html", "/html/admin.html", "/html/progress.html", "/html/vedomost.html", "/html/users.html", "/html/algorithm_settings.html",
            }
            owner_pages = {"/users.html", "/html/users.html"}
            if request.url.path in owner_pages and not is_owner(user):
                return Response(status_code=307, headers={"Location": "/"})
            if request.url.path in admin_pages and not can_manage_schedule(user):
                return Response(status_code=307, headers={"Location": "/"})
            admin_only = request.method not in {"GET", "HEAD", "OPTIONS"} and request.url.path not in {"/auth/login", "/auth/logout"}
            owner_only = request.url.path.startswith("/users/")
            if owner_only and not is_owner(user):
                return Response(content='{"detail":"Управление аккаунтами доступно только владельцу"}', status_code=403, media_type="application/json")
            if admin_only and not can_manage_schedule(user):
                return Response(content='{"detail":"Нужны права администратора"}', status_code=403, media_type="application/json")
        except HTTPException:
            if request.url.path.endswith(".html") or request.url.path == "/":
                return Response(status_code=307, headers={"Location": "/html/login.html"})
            return Response(content='{"detail":"Требуется авторизация"}', status_code=401, media_type="application/json")
        finally:
            db.close()
    response = await call_next(request)
    path = request.url.path
    generation_request = path == "/generate_schedule/stream" or (
        path.startswith("/generation-jobs/") and path.endswith("/cancel")
    )
    # The generation thread records its progress itself. Request auditing must
    # not compete for SQLite's write lock before a stream or cancellation replies.
    if audit_user_id and request.method not in {"GET", "HEAD", "OPTIONS"} and path != "/auth/logout" and not generation_request:
        record_request_audit(audit_user_id, request.method, path, response.status_code)
    return response


async def browser_security_headers(request: Request, call_next):
    response = await call_next(request)
    # FastAPI's interactive API documentation loads its own CDN scripts and
    # inline initializer. Application pages do not need either exception.
    docs = request.url.path in {"/docs", "/redoc"}
    scripts = "'self' https://cdn.jsdelivr.net 'unsafe-inline'" if docs else "'self'"
    styles = "'self' 'unsafe-inline' https://fonts.googleapis.com"
    if docs:
        styles += " https://cdn.jsdelivr.net"
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; script-src {scripts}; style-src {styles}; "
        "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response
