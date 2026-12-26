"""Session, CSRF, audit, and browser security middleware."""

import hmac
import logging
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, PlainTextResponse

from . import database
from .licensing import LicenseStorageError
from .security import can_manage_schedule, csrf_token, current_user, is_owner
from .services.audit import record_request_audit

logger = logging.getLogger(__name__)
_csrf_warning_lock = Lock()
_last_csrf_warning: dict[str, float] = {}
_SELF_SERVICE_POST_PATHS = {"/auth/mfa/setup", "/auth/mfa/confirm", "/auth/mfa/disable"}


def _warn_csrf(reason: str) -> None:
    now = monotonic()
    with _csrf_warning_lock:
        if now - _last_csrf_warning.get(reason, float("-inf")) < 60:
            return
        _last_csrf_warning[reason] = now
    logger.warning("event=csrf_rejected reason=%s status=403", reason)


def _request_route(request: Request) -> str:
    return getattr(request.scope.get("route"), "path", "<unmatched>")


async def log_http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 500:
        logger.error("event=http_failure method=%s route=%s status=%s",
                     request.method, _request_route(request), exc.status_code, exc_info=exc)
    return await http_exception_handler(request, exc)


async def log_server_error(request: Request, exc: Exception):
    logger.error("event=http_failure method=%s route=%s status=500",
                 request.method, _request_route(request), exc_info=exc)
    return PlainTextResponse("Internal Server Error", status_code=500)


async def protect_site(request: Request, call_next):
    public_paths = {"/login.html", "/html/login.html", "/auth/login", "/auth/csrf", "/health", "/docs", "/openapi.json", "/redoc", "/favicon.ico"}
    public_asset = request.url.path.endswith((".js", ".css"))
    read_only_export = request.url.path in {
        "/export/semester-source", "/export/semester-schedule", "/export/semester-schedule.pdf",
        "/export/semester-schedule.csv",
    }
    account_self_service = request.url.path in _SELF_SERVICE_POST_PATHS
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
                _warn_csrf("invalid_origin")
                return Response(content='{"detail":"Недопустимый источник запроса"}', status_code=403, media_type="application/json")
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            _warn_csrf("cross_site")
            return Response(content='{"detail":"Недопустимый источник запроса"}', status_code=403, media_type="application/json")
        nonce = request.cookies.get("elunavi_csrf", "")
        token = request.headers.get("x-csrf-token", "")
        if (len(nonce) != 64 or any(c not in "0123456789abcdef" for c in nonce)
                or len(token) != 64 or any(c not in "0123456789abcdef" for c in token)
                or not hmac.compare_digest(token, csrf_token(nonce, request.cookies.get("elunavi_session", "")))):
            _warn_csrf("missing_or_invalid_token")
            return Response(content='{"detail":"Неверный или отсутствующий CSRF-токен"}', status_code=403, media_type="application/json")
    if request.url.path not in public_paths and not public_asset and not request.url.path.startswith(("/docs/", "/redoc/")):
        db = database.SessionLocal()
        try:
            user = current_user(request, db)
            audit_user_id = user.id
            admin_pages = {
                "/teachers.html", "/groups_subjects.html", "/admin.html", "/progress.html", "/users.html", "/algorithm_settings.html",
                "/vedomost.html", "/html/teachers.html", "/html/groups_subjects.html", "/html/admin.html", "/html/progress.html", "/html/vedomost.html", "/html/users.html", "/html/algorithm_settings.html",
                "/college_catalog.html", "/html/college_catalog.html", "/audit.html", "/html/audit.html",
                "/html/academic_years.html",
                "/catalog_import.html", "/html/catalog_import.html",
            }
            owner_pages = {"/users.html", "/html/users.html"}
            if request.url.path in owner_pages and not is_owner(user):
                return Response(status_code=307, headers={"Location": "/"})
            if request.url.path in admin_pages and not can_manage_schedule(user):
                return Response(status_code=307, headers={"Location": "/"})
            admin_only = (not (read_only_export or account_self_service)
                          and request.method not in {"GET", "HEAD", "OPTIONS"}
                          and request.url.path not in {"/auth/login", "/auth/logout"})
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
    path = request.url.path
    license_store = getattr(request.app.state, "license_store", None)
    if (license_store and audit_user_id is not None
            and request.method not in {"GET", "HEAD", "OPTIONS"} and not read_only_export
            and path not in {"/license/", "/auth/logout", "/audit-logs/unlock", "/catalog-import/preview"}
            and not account_self_service
            and not (path.startswith("/generation-jobs/") and path.endswith("/cancel"))):
        try:
            license_status = await run_in_threadpool(license_store.status)
        except LicenseStorageError as exc:
            logger.error("event=license_storage_unavailable")
            return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Cache-Control": "no-store"})
        if license_status["status"] != "active":
            return JSONResponse(
                {"detail": "Лицензия не активна. Просмотр и экспорт доступны. Обратитесь к владельцу сайта."},
                status_code=402,
            )
    response = await call_next(request)
    generation_request = path == "/generate_schedule/stream" or (
        path.startswith("/generation-jobs/") and path.endswith("/cancel")
    )
    # The generation thread records its progress itself. Request auditing must
    # not compete for SQLite's write lock before a stream or cancellation replies.
    if (audit_user_id and not read_only_export and request.method not in {"GET", "HEAD", "OPTIONS"}
            and path not in {"/auth/logout", "/catalog-import/preview"} and not generation_request):
        record_request_audit(audit_user_id, request.method, path, response.status_code)
    return response


async def browser_security_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in {"/", "/license/"} or request.url.path.endswith(".html"):
        response.headers["Cache-Control"] = "no-store"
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
