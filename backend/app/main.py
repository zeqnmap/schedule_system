import os
import io
import json
import logging
import queue
import hmac
from hashlib import sha256
import secrets
import threading
from collections import Counter, defaultdict
from contextlib import ExitStack, asynccontextmanager
from datetime import date, timedelta, datetime, timezone
from pathlib import Path
from typing import Annotated, List, Optional
from urllib.parse import urlsplit
from xml.sax.saxutils import escape
from fastapi import FastAPI, Depends, HTTPException, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import StreamingResponse, RedirectResponse, FileResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from sqlalchemy.orm import Session
from sqlalchemy import or_, text
from sqlalchemy.exc import SQLAlchemyError

from . import models, schemas, database, solver
from .container_start import is_bootstrap_password_configured
from .services.database_backup import backup_lifespan
from .services.pdf_service import PdfService
from .services.schedule_validation import entry_room_names
from .services.teacher_workload import summarize_workload, scheduled_week_workload
from .api.auth import router as auth_router
from .api.rules import router as rules_router
from .api.publication import create_publication_router
from .data_access import (
    PlanAssignments, common_curator_hour_filter, group_has_classes_on_date, plan_scope,
    remove_entries_for_dates, schedule_entries_for_plans,
)
from .services.publication_service import (
    broadcast_pdf as broadcast_pdf_to_telegram,
    publish_pdf as publish_pdf_to_telegram,
    save_group_pdf as save_group_pdf_to_telegram,
    publish_student_package as publish_student_package_to_telegram,
    store_pdf as store_pdf_to_telegram,
    broadcast_student_groups as broadcast_student_groups_to_telegram,
)
from .security import (
    ADMIN_ROLE, OWNER_ROLE, SESSION_TTL, can_manage_schedule, current_user,
    hash_password, is_owner, make_session, require_admin, require_owner,
    require_user, user_role, verify_password, configure as configure_security,
    csrf_token,
)
from .migrations import require_current


logger = logging.getLogger(__name__)


def calendar_week_for_date(year_start: date, target: date) -> int:
    """Return the Monday-based timetable week containing target."""
    year_monday = year_start - timedelta(days=year_start.isoweekday() - 1)
    return max(1, ((target - year_monday).days // 7) + 1)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def write_audit(db: Session, user_id: int | None, action: str, method: str, path: str,
                status_code: int | None = None, entity_type: str | None = None,
                entity_id: str | None = None, details: str | None = None) -> None:
    db.add(models.AuditLog(
        user_id=user_id, action=action, method=method, path=path,
        status_code=status_code, entity_type=entity_type, entity_id=entity_id,
        details=details, created_at=utc_now(),
    ))


def record_request_audit(user_id: int, method: str, path: str, status_code: int) -> None:
    try:
        with database.SessionLocal() as audit_db:
            write_audit(audit_db, user_id, "request", method, path, status_code)
            audit_db.commit()
    except Exception:
        logger.exception(
            "Failed to write request audit for %s %s (status %s, user %s)",
            method, path, status_code, user_id,
        )


def load_env_file():
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file()

def validate_security_configuration() -> None:
    if os.getenv("APP_ENV", "").lower() not in {"production", "prod"}:
        return
    insecure = {
        "SESSION_SECRET": {"", "change-this-session-secret"},
        "BOT_SHARED_SECRET": {""},
    }
    invalid = [name for name, rejected in insecure.items() if os.getenv(name, "") in rejected]
    if len(os.getenv("SESSION_SECRET", "")) < 32 and "SESSION_SECRET" not in invalid:
        invalid.append("SESSION_SECRET")
    if invalid:
        raise RuntimeError(
            "Некорректные настройки production: " + ", ".join(invalid)
            + ". Проверьте непустые нестандартные значения; SESSION_SECRET должен содержать не менее 32 символов."
        )


validate_security_configuration()
configure_security(os.getenv("SESSION_SECRET", "change-this-session-secret"))

require_current()

@asynccontextmanager
async def application_lifespan(app: FastAPI):
    with database.SessionLocal() as db:
        lock = acquire_generation_lock(db)
        if lock is not None:
            with lock:
                interrupt_unfinished_generation_jobs(db)
                db.commit()
    async with backup_lifespan(app):
        yield


app = FastAPI(title="Schedule System API", lifespan=application_lifespan)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(Path(__file__).resolve().parents[2] / "frontend" / "images" / "elunavi-logo.png", media_type="image/png")

app.include_router(auth_router)
app.include_router(rules_router)


@app.get("/health", include_in_schema=False)
def health(db: Session = Depends(database.get_db)):
    try:
        db.execute(text("SELECT 1 FROM users LIMIT 1"))
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="База данных недоступна") from exc
    return {"status": "ok"}


@app.get("/auth/csrf", include_in_schema=False)
def csrf(request: Request, response: Response):
    nonce = request.cookies.get("schedule_csrf", "")
    if len(nonce) != 64 or any(c not in "0123456789abcdef" for c in nonce):
        nonce = secrets.token_hex(32)
        secure = os.getenv("SESSION_COOKIE_SECURE", "0").lower() in {"1", "true", "yes"}
        response.set_cookie("schedule_csrf", nonce, httponly=True, secure=secure, samesite="strict", max_age=SESSION_TTL)
    response.headers["Cache-Control"] = "no-store"
    return {"token": csrf_token(nonce, request.cookies.get("schedule_session", ""))}


@app.middleware("http")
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


@app.middleware("http")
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


def bootstrap_admin():
    db = database.SessionLocal()
    try:
        if db.query(models.User).count() == 0:
            password = os.getenv("ADMIN_PASSWORD", "")
            if not is_bootstrap_password_configured(password):
                raise RuntimeError("Для создания первого владельца задайте собственный ADMIN_PASSWORD.")
            db.add(models.User(
                login=os.getenv("ADMIN_LOGIN", "admin").strip(),
                password_hash=hash_password(password),
                role=OWNER_ROLE,
                is_admin=True,
            ))
            db.commit()
    finally:
        db.close()


bootstrap_admin()


@app.get("/", include_in_schema=False)
def home_page():
    return RedirectResponse("/html/index.html")


@app.get("/{page_name}.html", include_in_schema=False)
def legacy_page(page_name: str):
    allowed_pages = {"index", "login", "groups_subjects", "teachers", "admin", "progress", "users", "algorithm_settings"}
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="Страница не найдена")
    return RedirectResponse(f"/html/{page_name}.html")


# ----------------- КАБИНЕТЫ (НОВОЕ) -----------------
@app.post("/rooms/", response_model=schemas.RoomOut)
def create_room(room: schemas.RoomCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db_room = models.Room(**room.model_dump())
    db.add(db_room)
    db.commit()
    db.refresh(db_room)
    return db_room


@app.get("/rooms/", response_model=List[schemas.RoomOut])
def read_rooms(skip: int = 0, limit: Optional[int] = None, db: Session = Depends(database.get_db)):
    return db.query(models.Room).order_by(models.Room.id).offset(skip).limit(limit).all()


@app.put("/rooms/{room_id}", response_model=schemas.RoomOut)
def update_room(room_id: int, room_data: schemas.RoomUpdate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    room = db.query(models.Room).filter_by(id=room_id).first()
    if not room:
        raise HTTPException(status_code=404, detail="Кабинет не найден")
    normalized_name = room_data.name.strip()
    if not normalized_name:
        raise HTTPException(status_code=400, detail="Укажите название кабинета")
    duplicate = db.query(models.Room).filter(models.Room.name == normalized_name, models.Room.id != room_id).first()
    if duplicate:
        raise HTTPException(status_code=409, detail="Кабинет с таким названием уже существует")
    # A rename is unsafe once the text name is referenced by plans or history.
    if normalized_name != room.name and (
        db.query(models.CoursePlan).filter(or_(models.CoursePlan.room_name == room.name, models.CoursePlan.room2_name == room.name)).first()
        or db.query(models.ScheduleEntry).filter(or_(models.ScheduleEntry.room_name == room.name, models.ScheduleEntry.room2_name == room.name)).first()
    ):
        raise HTTPException(status_code=409, detail="Нельзя переименовать кабинет, пока он используется в плане или расписании")
    room.name = normalized_name
    room.max_simultaneous_groups = room_data.max_simultaneous_groups
    db.commit()
    db.refresh(room)
    return room


@app.delete("/rooms/{room_id}")
def delete_room(room_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if not db.query(models.Room).filter_by(id=room_id).first():
        raise HTTPException(status_code=404, detail="Кабинет не найден")
    if db.query(models.Teacher).filter_by(room_id=room_id).first():
        raise HTTPException(status_code=409, detail="Кабинет назначен преподавателю")
    room = db.query(models.Room).filter_by(id=room_id).first()
    room_name = room.name.strip()
    if db.query(models.CoursePlan).filter(or_(models.CoursePlan.room_name == room_name, models.CoursePlan.room2_name == room_name)).first():
        raise HTTPException(status_code=409, detail="Кабинет используется в учебном плане")
    if db.query(models.ScheduleEntry).filter(or_(models.ScheduleEntry.room_name == room_name, models.ScheduleEntry.room2_name == room_name)).first():
        raise HTTPException(status_code=409, detail="Кабинет используется в расписании")
    if db.query(models.Group).filter_by(curator_room_name=room_name).first() or db.query(models.CuratorHour).filter_by(room_name=room_name).first() or db.query(models.GroupCuratorHourOverride).filter_by(room_name=room_name).first():
        raise HTTPException(status_code=409, detail="Кабинет используется кураторским или информационным часом")
    db.delete(room)
    db.commit()
    return {"ok": True}


# ----------------- ПРЕПОДАВАТЕЛИ -----------------
@app.post("/teachers/", response_model=schemas.TeacherOut)
def create_teacher(teacher: schemas.TeacherCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db_teacher = models.Teacher(**teacher.model_dump())
    db.add(db_teacher)
    db.commit()
    db.refresh(db_teacher)
    # Ручное добавление room_name для ответа
    room = db.query(models.Room).filter(models.Room.id == db_teacher.room_id).first()
    db_teacher.room_name = room.name if room else None
    return db_teacher


@app.get("/teachers/", response_model=List[schemas.TeacherOut])
def read_teachers(skip: int = 0, limit: Optional[int] = None, db: Session = Depends(database.get_db)):
    teachers = db.query(models.Teacher).order_by(models.Teacher.id).offset(skip).limit(limit).all()
    rooms_dict = {r.id: r.name for r in db.query(models.Room).all()}
    for t in teachers:
        t.room_name = rooms_dict.get(t.room_id)
    return teachers


@app.put("/teachers/{teacher_id}", response_model=schemas.TeacherOut)
def update_teacher(teacher_id: int, teacher_data: schemas.TeacherCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    teacher = db.query(models.Teacher).filter(models.Teacher.id == teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Преподаватель не найден")
    for key, value in teacher_data.model_dump().items(): setattr(teacher, key, value)
    db.commit()
    db.refresh(teacher)
    room = db.query(models.Room).filter(models.Room.id == teacher.room_id).first()
    teacher.room_name = room.name if room else None
    return teacher


@app.put("/teachers/{teacher_id}/vacation-weeks", response_model=schemas.TeacherOut)
def update_teacher_vacation_weeks(teacher_id: int, data: schemas.TeacherVacationWeeks, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    teacher = db.query(models.Teacher).filter(models.Teacher.id == teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Преподаватель не найден")
    weeks = sorted({int(week) for week in data.weeks if 1 <= int(week) <= 52})
    teacher.vacation_weeks = ",".join(map(str, weeks))
    db.commit()
    db.refresh(teacher)
    room = db.query(models.Room).filter(models.Room.id == teacher.room_id).first()
    teacher.room_name = room.name if room else None
    return teacher


def validate_curator_override_conflicts(
    db: Session,
    group_id: int,
    hour: models.CuratorHour,
    academic_year_id: int,
    schedule_date: date,
    teacher_id: Optional[int],
    room_name: Optional[str],
    is_hidden: bool,
):
    """Check the effective curator slot against lessons and every other curator slot."""
    if is_hidden:
        return
    if teacher_id:
        teacher = db.query(models.Teacher).filter_by(id=teacher_id).first()
        if not teacher:
            raise HTTPException(status_code=404, detail="Преподаватель не найден")
        if not teacher_works_on_day(teacher, schedule_date.isoweekday()):
            raise HTTPException(status_code=409, detail="Преподаватель не работает в выбранный день")
        if is_teacher_on_date_vacation(teacher_id, academic_year_id, schedule_date, db):
            raise HTTPException(status_code=409, detail="Преподаватель находится в отпуске в выбранную дату")

    overrides = {
        (item.group_id, item.curator_hour_id): item
        for item in db.query(models.GroupCuratorHourOverride).filter_by(schedule_date=schedule_date).all()
    }
    all_group_ids = [row[0] for row in db.query(models.Group.id).all()]
    normalized_room = room_name.strip() if room_name else None

    for offset in range(hour.duration):
        slot = hour.time_slot + offset
        entries = db.query(models.ScheduleEntry).filter(
            models.ScheduleEntry.academic_year_id == academic_year_id,
            models.ScheduleEntry.schedule_date == schedule_date,
            models.ScheduleEntry.time_slot == slot,
        ).all()
        if teacher_id and any(teacher_id in {entry.teacher_id, entry.teacher2_id} for entry in entries):
            raise HTTPException(status_code=409, detail="Преподаватель уже занят в этот день и урок")
        if normalized_room and normalized_room != "Без кабинета" and any(normalized_room in entry_room_names(entry) for entry in entries):
            raise HTTPException(status_code=409, detail="Кабинет уже занят в этот день и урок")

        same_time_hours = db.query(models.CuratorHour).filter(
            models.CuratorHour.is_active.is_(True),
            models.CuratorHour.day_of_week == schedule_date.isoweekday(),
            models.CuratorHour.time_slot <= slot,
            models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
        ).all()
        for other_hour in same_time_hours:
            target_group_ids = all_group_ids if not other_hour.group_id else [other_hour.group_id]
            for other_group_id in target_group_ids:
                if other_hour.id == hour.id and other_group_id == group_id:
                    continue
                if not group_has_classes_on_date(db, other_group_id, academic_year_id, schedule_date):
                    continue
                override = overrides.get((other_group_id, other_hour.id))
                if override and override.is_hidden:
                    continue
                other_group = db.query(models.Group).filter_by(id=other_group_id).first()
                other_teacher_id = override.teacher_id if override and override.teacher_id is not None else (other_hour.teacher_id or other_group.curator_teacher_id)
                other_room = override.room_name if override and override.room_name is not None else (other_hour.room_name or other_group.curator_room_name)
                if teacher_id and teacher_id == other_teacher_id:
                    raise HTTPException(status_code=409, detail="Этот преподаватель уже занят кураторским или информационным часом")
                if normalized_room and normalized_room != "Без кабинета" and other_room and normalized_room == other_room.strip():
                    raise HTTPException(status_code=409, detail="Этот кабинет уже занят кураторским или информационным часом")


@app.get("/teacher-vacations/", response_model=List[schemas.TeacherVacationOut])
def read_teacher_vacations(teacher_id: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    query = db.query(models.TeacherVacation)
    if teacher_id:
        query = query.filter(models.TeacherVacation.teacher_id == teacher_id)
    if academic_year_id:
        query = query.filter(models.TeacherVacation.academic_year_id == academic_year_id)
    return query.order_by(models.TeacherVacation.start_date).all()


@app.post("/teacher-vacations/", response_model=schemas.TeacherVacationOut)
def create_teacher_vacation(data: schemas.TeacherVacationCreate, response: Response, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if data.end_date < data.start_date:
        raise HTTPException(status_code=400, detail="Дата окончания отпуска раньше даты начала")
    if not db.query(models.Teacher).filter_by(id=data.teacher_id).first() or not db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first():
        raise HTTPException(status_code=404, detail="Преподаватель или учебный год не найден")
    vacation = models.TeacherVacation(**data.model_dump())
    db.add(vacation)
    removed = remove_entries_for_dates(db, data.academic_year_id, data.start_date, data.end_date, data.teacher_id)
    db.commit(); db.refresh(vacation); response.headers["X-Removed-Schedule-Entries"] = str(removed)
    return vacation


@app.delete("/teacher-vacations/{vacation_id}")
def delete_teacher_vacation(vacation_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    vacation = db.query(models.TeacherVacation).filter_by(id=vacation_id).first()
    if not vacation:
        raise HTTPException(status_code=404, detail="Период отпуска не найден")
    db.delete(vacation); db.commit()
    return {"ok": True}


@app.delete("/teachers/{teacher_id}")
def delete_teacher(teacher_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    teacher = db.query(models.Teacher).filter_by(id=teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Преподаватель не найден")
    if db.query(models.CoursePlan).filter(or_(models.CoursePlan.teacher_id == teacher_id, models.CoursePlan.teacher2_id == teacher_id)).first():
        raise HTTPException(status_code=409, detail="Преподаватель используется в учебном плане")
    if db.query(models.ScheduleEntry).filter(or_(models.ScheduleEntry.teacher_id == teacher_id, models.ScheduleEntry.teacher2_id == teacher_id)).first():
        raise HTTPException(status_code=409, detail="Преподаватель используется в расписании")
    if db.query(models.CuratorHour).filter_by(teacher_id=teacher_id).first() or db.query(models.Group).filter_by(curator_teacher_id=teacher_id).first() or db.query(models.GroupCuratorHourOverride).filter_by(teacher_id=teacher_id).first():
        raise HTTPException(status_code=409, detail="Преподаватель назначен куратором")
    if db.query(models.TeacherVacation).filter_by(teacher_id=teacher_id).first():
        raise HTTPException(status_code=409, detail="Для преподавателя указан период отпуска")
    db.delete(teacher)
    db.commit()
    return {"ok": True}


@app.get("/teachers-workload/week")
def get_teachers_week_workload(week_start: date, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    if week_start.weekday() != 0:
        raise HTTPException(status_code=400, detail="Начало недели должно приходиться на понедельник")
    return scheduled_week_workload(db, week_start)


@app.get("/teachers-workload/")
def get_teachers_workload(
    academic_year_id: Optional[int] = None,
    term_number: Optional[int] = Query(default=None, ge=1),
    db: Session = Depends(database.get_db),
):
    years = db.query(models.AcademicYear)
    default_year = years.order_by(
        models.AcademicYear.is_active.desc(), models.AcademicYear.start_date.desc(),
        models.AcademicYear.id.desc(),
    ).first()
    year = default_year if academic_year_id is None else db.get(models.AcademicYear, academic_year_id)
    if academic_year_id is not None and year is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    return summarize_workload(db, year, term_number, year is not None and year == default_year)


# ----------------- ГРУППЫ -----------------
@app.get("/academic-years/", response_model=List[schemas.AcademicYearOut])
def read_academic_years(db: Session = Depends(database.get_db)):
    return db.query(models.AcademicYear).order_by(models.AcademicYear.start_date.desc(), models.AcademicYear.id.desc()).all()


def set_active_academic_year(db: Session, year_id: int) -> None:
    db.query(models.AcademicYear).filter(
        or_(models.AcademicYear.id == year_id, models.AcademicYear.is_active.is_(True)),
    ).update({models.AcademicYear.is_active: models.AcademicYear.id == year_id}, synchronize_session=False)


def ensure_lessons_fit_calendar(lessons, year, start_date: date, end_date: date, scope: str) -> None:
    for lesson in lessons.yield_per(500):
        lesson_date = lesson.schedule_date
        if lesson_date is None and lesson.week_number and lesson.day_of_week:
            lesson_date = solver.calendar_date_for_slot(year, lesson.week_number, lesson.day_of_week - 1)
        if lesson_date is None:
            raise HTTPException(status_code=409, detail=f"Не удалось определить дату занятия №{lesson.id}. Проверьте расписание перед изменением дат.")
        if not start_date <= lesson_date <= end_date:
            group = lesson.group.number if lesson.group else lesson.group_id
            raise HTTPException(
                status_code=409,
                detail=f"Занятие №{lesson.id} группы {group} от {lesson_date:%d.%m.%Y} окажется за пределами {scope}.",
            )


def validate_academic_year_dates(db: Session, year: models.AcademicYear, start_date: date, end_date: date) -> None:
    terms_query = db.query(models.GroupTerm).filter_by(academic_year_id=year.id)
    lessons = db.query(models.ScheduleEntry).filter(or_(
        models.ScheduleEntry.academic_year_id == year.id,
        models.ScheduleEntry.term_id.in_(terms_query.with_entities(models.GroupTerm.id)),
    ))
    archives = db.query(models.ArchivedWeek).filter_by(academic_year_id=year.id, is_archived=True)
    week_start_changed = start_date - timedelta(days=start_date.weekday()) != solver.calendar_date_for_slot(year, 1, 0)
    if week_start_changed and (
        lessons.with_entities(models.ScheduleEntry.id).first() or archives.with_entities(models.ArchivedWeek.id).first()
    ):
        raise HTTPException(
            status_code=409,
            detail="Новое начало учебного года изменит нумерацию недель. В году есть занятия или архивные недели, поэтому требуется отдельный пересчёт расписания.",
        )
    ensure_lessons_fit_calendar(lessons, year, start_date, end_date, "учебного года")

    last_week = calendar_week_for_date(start_date, end_date)
    outside_archive = archives.filter(models.ArchivedWeek.week_number > last_week).first()
    if outside_archive:
        raise HTTPException(status_code=409, detail=f"Архивная неделя №{outside_archive.week_number} окажется за пределами учебного года.")

    for term in terms_query:
        term_start = term.start_date or max(year.start_date, solver.calendar_date_for_slot(year, term.start_week, 0))
        term_end = term.end_date or min(year.end_date, solver.calendar_date_for_slot(year, term.start_week + term.weeks - 1, 6))
        if not start_date <= term_start <= term_end <= end_date:
            group = term.group.number if term.group else term.group_id
            raise HTTPException(status_code=409, detail=f"Семестр «{term.name}» группы {group} окажется за пределами учебного года.")
        if week_start_changed:
            term.start_week = calendar_week_for_date(start_date, term_start)
            term.weeks = calendar_week_for_date(start_date, term_end) - term.start_week + 1
            term.start_date, term.end_date = term_start, term_end


@app.post("/academic-years/", response_model=schemas.AcademicYearOut)
def create_academic_year(data: schemas.AcademicYearCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    name = data.name.strip()
    if not name or data.end_date < data.start_date:
        raise HTTPException(status_code=400, detail="Проверьте название и даты учебного года")
    if db.query(models.AcademicYear).filter(models.AcademicYear.name == name).first():
        raise HTTPException(status_code=409, detail="Такой учебный год уже существует")
    if data.is_active:
        db.query(models.AcademicYear).update({models.AcademicYear.is_active: False}, synchronize_session=False)
    year = models.AcademicYear(name=name, start_date=data.start_date, end_date=data.end_date, is_active=data.is_active)
    db.add(year); db.commit(); db.refresh(year)
    return year


@app.put("/academic-years/{year_id}", response_model=schemas.AcademicYearOut)
def update_academic_year(year_id: int, data: schemas.AcademicYearCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    year = db.query(models.AcademicYear).filter_by(id=year_id).first()
    if not year: raise HTTPException(status_code=404, detail="Учебный год не найден")
    if data.end_date < data.start_date: raise HTTPException(status_code=400, detail="Дата окончания раньше даты начала")
    duplicate = db.query(models.AcademicYear).filter(models.AcademicYear.name == data.name.strip(), models.AcademicYear.id != year_id).first()
    if duplicate: raise HTTPException(status_code=409, detail="Такой учебный год уже существует")
    if (data.start_date, data.end_date) != (year.start_date, year.end_date):
        validate_academic_year_dates(db, year, data.start_date, data.end_date)
    if "is_active" in data.model_fields_set:
        if data.is_active:
            set_active_academic_year(db, year_id)
        else:
            year.is_active = False
    year.name, year.start_date, year.end_date = data.name.strip(), data.start_date, data.end_date
    db.commit(); db.refresh(year); return year


@app.post("/academic-years/{year_id}/activate", response_model=schemas.AcademicYearOut)
def activate_academic_year(year_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    year = db.query(models.AcademicYear).filter_by(id=year_id).first()
    if not year: raise HTTPException(status_code=404, detail="Учебный год не найден")
    set_active_academic_year(db, year_id)
    db.commit(); db.refresh(year); return year


@app.get("/academic-days-off/", response_model=List[schemas.AcademicDayOffOut])
def read_academic_days_off(academic_year_id: int, db: Session = Depends(database.get_db)):
    return db.query(models.AcademicDayOff).filter_by(academic_year_id=academic_year_id).order_by(models.AcademicDayOff.day_date).all()


@app.post("/academic-days-off/", response_model=schemas.AcademicDayOffOut)
def create_academic_day_off(data: schemas.AcademicDayOffCreate, response: Response, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    year = db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first()
    if not year or data.day_date < year.start_date or data.day_date > year.end_date:
        raise HTTPException(status_code=400, detail="Дата должна находиться внутри выбранного учебного года")
    existing = db.query(models.AcademicDayOff).filter_by(academic_year_id=data.academic_year_id, day_date=data.day_date).first()
    if existing:
        return existing
    day_off = models.AcademicDayOff(**data.model_dump())
    db.add(day_off)
    removed = remove_entries_for_dates(db, data.academic_year_id, data.day_date, data.day_date)
    db.commit(); db.refresh(day_off); response.headers["X-Removed-Schedule-Entries"] = str(removed)
    return day_off


@app.delete("/academic-days-off/{day_off_id}")
def delete_academic_day_off(day_off_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    day_off = db.query(models.AcademicDayOff).filter_by(id=day_off_id).first()
    if not day_off:
        raise HTTPException(status_code=404, detail="Выходной не найден")
    db.delete(day_off); db.commit()
    return {"ok": True}


@app.get("/group-break-days/", response_model=List[schemas.GroupBreakDayOut])
def read_group_break_days(group_id: int, academic_year_id: int, db: Session = Depends(database.get_db)):
    return db.query(models.GroupBreakDay).filter_by(
        group_id=group_id, academic_year_id=academic_year_id
    ).order_by(models.GroupBreakDay.day_date).all()


@app.post("/group-break-days/", response_model=schemas.GroupBreakDayOut)
def create_group_break_day(data: schemas.GroupBreakDayCreate, response: Response, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter_by(id=data.group_id).first()
    year = db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first()
    if not group or not year:
        raise HTTPException(status_code=404, detail="Группа или учебный год не найдены")
    in_group_term = db.query(models.GroupTerm).filter(
        models.GroupTerm.group_id == data.group_id,
        models.GroupTerm.academic_year_id == data.academic_year_id,
        models.GroupTerm.start_date <= data.day_date,
        models.GroupTerm.end_date >= data.day_date,
    ).first()
    if not in_group_term:
        raise HTTPException(status_code=400, detail="Дата должна находиться в одном из семестров выбранной группы")
    existing = db.query(models.GroupBreakDay).filter_by(
        group_id=data.group_id, academic_year_id=data.academic_year_id, day_date=data.day_date
    ).first()
    if existing:
        return existing
    item = models.GroupBreakDay(**data.model_dump())
    db.add(item)
    removed = remove_entries_for_dates(
        db, data.academic_year_id, data.day_date, data.day_date, group_id=data.group_id
    )
    db.commit(); db.refresh(item)
    response.headers["X-Removed-Schedule-Entries"] = str(removed)
    return item


@app.post("/group-break-days/range/", response_model=List[schemas.GroupBreakDayOut])
def create_group_break_range(data: schemas.GroupBreakRangeCreate, response: Response, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter_by(id=data.group_id).first()
    year = db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first()
    if not group or not year:
        raise HTTPException(status_code=404, detail="Группа или учебный год не найдены")

    start_date, end_date = sorted((data.start_date, data.end_date))
    terms = db.query(models.GroupTerm).filter_by(
        group_id=data.group_id, academic_year_id=data.academic_year_id
    ).all()
    if not terms:
        raise HTTPException(status_code=400, detail="Для выбранной группы нет семестров в этом учебном году")

    common_days_off = {
        item.day_date for item in db.query(models.AcademicDayOff).filter_by(academic_year_id=data.academic_year_id).all()
    }
    existing_dates = {
        item.day_date for item in db.query(models.GroupBreakDay).filter_by(
            group_id=data.group_id, academic_year_id=data.academic_year_id
        ).all()
    }
    new_items, removed = [], 0
    current = start_date
    while current <= end_date:
        in_term = any(term.start_date <= current <= term.end_date for term in terms)
        is_working_day = current.weekday() != 6 and (group.has_saturday or current.weekday() != 5)
        if in_term and is_working_day and current not in common_days_off and current not in existing_dates:
            item = models.GroupBreakDay(
                academic_year_id=data.academic_year_id,
                group_id=data.group_id,
                day_date=current,
                title=data.title or "Перерыв группы",
            )
            db.add(item)
            new_items.append(item)
            removed += remove_entries_for_dates(db, data.academic_year_id, current, current, group_id=data.group_id)
        current += timedelta(days=1)

    if not new_items:
        raise HTTPException(status_code=400, detail="В выбранном диапазоне нет доступных учебных дней")
    db.commit()
    for item in new_items:
        db.refresh(item)
    response.headers["X-Removed-Schedule-Entries"] = str(removed)
    response.headers["X-Added-Group-Break-Days"] = str(len(new_items))
    return new_items


@app.delete("/group-break-days/{break_day_id}")
def delete_group_break_day(break_day_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    item = db.query(models.GroupBreakDay).filter_by(id=break_day_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Перерыв группы не найден")
    db.delete(item); db.commit()
    return {"ok": True}


@app.post("/groups/", response_model=schemas.GroupOut)
def create_group(group: schemas.GroupCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    validate_group_curator_assignment(None, group.curator_teacher_id, group.curator_room_name, db)
    db_group = models.Group(**group.model_dump())
    db.add(db_group)
    db.commit()
    db.refresh(db_group)
    ensure_group_first_term(db, db_group)
    return db_group


@app.get("/groups/", response_model=List[schemas.GroupOut])
def read_groups(skip: int = 0, limit: Optional[int] = None, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    return db.query(models.Group).order_by(models.Group.id).offset(skip).limit(limit).all()


@app.post("/groups/schedule-settings/", response_model=List[schemas.GroupOut])
def update_group_schedule_settings(settings: List[schemas.GroupScheduleSetting], _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    ids = [setting.group_id for setting in settings]
    if len(ids) != len(set(ids)):
        raise HTTPException(status_code=400, detail="Группа указана несколько раз")
    groups = db.query(models.Group).filter(models.Group.id.in_(ids)).all()
    by_id = {group.id: group for group in groups}
    if len(by_id) != len(ids):
        raise HTTPException(status_code=404, detail="Одна из групп не найдена")
    for setting in settings:
        group = by_id[setting.group_id]
        group.weekly_hours = setting.weekly_hours
        group.has_saturday = setting.has_saturday
    db.commit()
    return [by_id[group_id] for group_id in ids]


@app.put("/groups/{group_id}", response_model=schemas.GroupOut)
def update_group(group_id: int, group_data: schemas.GroupCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter(models.Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    validate_group_curator_assignment(group_id, group_data.curator_teacher_id, group_data.curator_room_name, db)
    group.number = group_data.number
    group.course = group_data.course
    group.has_saturday = group_data.has_saturday
    group.weekly_hours = max(1, min(72, int(group_data.weekly_hours)))
    group.semester_weeks = group_data.semester_weeks
    group.curator_teacher_id = group_data.curator_teacher_id
    group.curator_room_name = group_data.curator_room_name
    db.commit()
    db.refresh(group)
    return group


def ensure_group_first_term(db: Session, group: models.Group):
    """Offer a default period when a group is first added to the active year."""
    year = db.query(models.AcademicYear).filter_by(is_active=True).first()
    if not year:
        return None
    existing = db.query(models.GroupTerm).filter_by(group_id=group.id, academic_year_id=year.id).first()
    if existing:
        return existing
    end_date = min(year.end_date, year.start_date + timedelta(days=max(1, group.semester_weeks or 20) * 7 - 1))
    term = models.GroupTerm(
        academic_year_id=year.id, group_id=group.id, term_number=1, name="1 семестр",
        start_week=1, weeks=calendar_week_for_date(year.start_date, end_date),
        start_date=year.start_date, end_date=end_date, is_active=True, is_locked=False,
    )
    db.add(term)
    db.commit()
    return term


def validate_group_curator_assignment(group_id: int, teacher_id: Optional[int], room_name: Optional[str], db: Session):
    """A global curator slot is simultaneous for every group; resources cannot be shared."""
    if teacher_id is not None and not db.query(models.Teacher).filter_by(id=teacher_id).first():
        raise HTTPException(status_code=404, detail="Куратор не найден")
    room_name = (room_name or "").strip() or None
    slots = db.query(models.CuratorHour).filter(
        models.CuratorHour.is_active.is_(True), common_curator_hour_filter()
    ).all()
    for slot in slots:
        occupied_entries = db.query(models.ScheduleEntry).filter(
            models.ScheduleEntry.day_of_week == slot.day_of_week,
            models.ScheduleEntry.time_slot >= slot.time_slot,
            models.ScheduleEntry.time_slot < slot.time_slot + slot.duration,
        ).all()
        if teacher_id and any(teacher_id in {entry.teacher_id, entry.teacher2_id} for entry in occupied_entries):
            raise HTTPException(status_code=409, detail="Этот куратор уже ведёт занятие в выбранный день и урок")
        if room_name and any(room_name in entry_room_names(entry) for entry in occupied_entries):
            raise HTTPException(status_code=409, detail="Этот кабинет уже занят в выбранный день и урок")
        for other in db.query(models.Group).filter(models.Group.id != group_id if group_id is not None else True).all():
            if teacher_id and teacher_id == other.curator_teacher_id:
                raise HTTPException(status_code=409, detail="Этот куратор уже назначен другой группе на общий кураторский час")
            if room_name and room_name == (other.curator_room_name or '').strip():
                raise HTTPException(status_code=409, detail="Этот кабинет уже назначен другой группе на общий кураторский час")

@app.patch("/groups/{group_id}/curator-assignment", response_model=schemas.GroupOut)
def update_group_curator_assignment(group_id: int, data: dict, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter_by(id=group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    teacher_id = data.get("curator_teacher_id")
    validate_group_curator_assignment(group_id, teacher_id, data.get("curator_room_name"), db)
    group.curator_teacher_id = teacher_id
    group.curator_room_name = (data.get("curator_room_name") or "").strip() or None
    db.commit(); db.refresh(group)
    return group


@app.delete("/groups/{group_id}")
def delete_group(group_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter_by(id=group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    if db.query(models.CoursePlan).filter_by(group_id=group_id).first() or db.query(models.ScheduleEntry).filter_by(group_id=group_id).first():
        raise HTTPException(status_code=409, detail="Группа используется в учебных планах или расписании")
    if db.query(models.GroupTerm).filter_by(group_id=group_id, is_locked=True).first():
        raise HTTPException(status_code=409, detail="Группа содержит завершённый семестр и не может быть удалена")
    # A new group receives an empty first term automatically. Remove that
    # metadata together with the otherwise unused group.
    db.query(models.GroupCuratorHourOverride).filter_by(group_id=group_id).delete(synchronize_session=False)
    db.query(models.GroupBreakDay).filter_by(group_id=group_id).delete(synchronize_session=False)
    db.query(models.ArchivedWeek).filter_by(group_id=group_id).delete(synchronize_session=False)
    db.query(models.CuratorHour).filter_by(group_id=group_id).delete(synchronize_session=False)
    db.query(models.GroupTerm).filter_by(group_id=group_id).delete(synchronize_session=False)
    db.delete(group)
    db.commit()
    return {"ok": True}


@app.post("/groups/{group_id}/toggle-saturday")
def toggle_group_saturday(group_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter(models.Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    group.has_saturday = not bool(group.has_saturday)
    db.commit()
    db.refresh(group)
    return group


@app.post("/groups/{group_id}/set-weekly-hours")
def set_group_weekly_hours(group_id: int, payload: dict, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter(models.Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    group.weekly_hours = max(1, min(72, int(payload.get("weekly_hours", 30))))
    db.commit()
    db.refresh(group)
    return group


@app.get("/group-terms/", response_model=List[schemas.GroupTermOut])
def read_group_terms(group_id: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    query = db.query(models.GroupTerm).filter(models.GroupTerm.is_active.is_(True))
    if group_id:
        query = query.filter(models.GroupTerm.group_id == group_id)
    if academic_year_id:
        query = query.filter(models.GroupTerm.academic_year_id == academic_year_id)
    return query.order_by(models.GroupTerm.group_id, models.GroupTerm.term_number).all()


@app.post("/group-terms/", response_model=schemas.GroupTermOut)
def create_group_term(data: schemas.GroupTermCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    group = db.query(models.Group).filter_by(id=data.group_id).first()
    if not group or data.end_date < data.start_date or data.term_number < 1:
        raise HTTPException(status_code=400, detail="Проверьте группу, даты и номер семестра")
    year = db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first() if data.academic_year_id else db.query(models.AcademicYear).filter_by(is_active=True).first()
    if not year:
        raise HTTPException(status_code=404, detail="Выберите существующий учебный год")
    if data.start_date < year.start_date or data.end_date > year.end_date:
        raise HTTPException(status_code=400, detail="Семестр должен находиться внутри учебного года")
    overlap = db.query(models.GroupTerm).filter(
        models.GroupTerm.group_id == data.group_id,
        models.GroupTerm.academic_year_id == year.id,
        models.GroupTerm.is_active.is_(True),
        models.GroupTerm.start_date <= data.end_date,
        models.GroupTerm.end_date >= data.start_date,
    ).first()
    if overlap:
        raise HTTPException(status_code=409, detail=f"Даты пересекаются с периодом «{overlap.name}» этой группы")
    start_week = calendar_week_for_date(year.start_date, data.start_date)
    weeks = calendar_week_for_date(year.start_date, data.end_date) - start_week + 1
    term = models.GroupTerm(academic_year_id=year.id, group_id=data.group_id, term_number=data.term_number, name=data.name, start_week=start_week, weeks=weeks, start_date=data.start_date, end_date=data.end_date, weekly_hours_limit=data.weekly_hours_limit, is_active=True, is_locked=False)
    db.add(term); db.commit(); db.refresh(term)
    return term


@app.put("/group-terms/{term_id}", response_model=schemas.GroupTermOut)
def update_group_term(term_id: int, data: schemas.GroupTermCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    term = db.query(models.GroupTerm).filter_by(id=term_id).first()
    if not term:
        raise HTTPException(status_code=404, detail="Семестр не найден")
    if term.is_locked:
        raise HTTPException(status_code=409, detail="Завершённый семестр нельзя менять: уроки в нём доступны только для ручного редактирования")
    if data.group_id != term.group_id or data.academic_year_id not in (None, term.academic_year_id):
        raise HTTPException(status_code=400, detail="Семестр принадлежит другой группе или учебному году")
    year = term.academic_year
    dates_changed = (data.start_date, data.end_date) != (term.start_date, term.end_date)
    if dates_changed:
        if not year.start_date <= data.start_date <= data.end_date <= year.end_date:
            raise HTTPException(status_code=400, detail="Семестр должен находиться внутри учебного года")
        lessons = db.query(models.ScheduleEntry).filter_by(term_id=term.id)
        ensure_lessons_fit_calendar(lessons, year, data.start_date, data.end_date, "семестра")
    calculated_end = data.end_date
    overlaps = db.query(models.GroupTerm).filter(
        models.GroupTerm.id != term.id,
        models.GroupTerm.group_id == term.group_id,
        models.GroupTerm.academic_year_id == term.academic_year_id,
        models.GroupTerm.is_active.is_(True),
        models.GroupTerm.start_date <= calculated_end,
        models.GroupTerm.end_date >= data.start_date,
    ).first()
    if overlaps:
        raise HTTPException(status_code=409, detail=f"Даты пересекаются с периодом «{overlaps.name}» этой группы")
    term.name = data.name.strip() or term.name
    term.start_date = data.start_date
    term.end_date = calculated_end
    term.start_week = calendar_week_for_date(year.start_date, data.start_date)
    term.weeks = calendar_week_for_date(year.start_date, calculated_end) - term.start_week + 1
    if "weekly_hours_limit" in data.model_fields_set:
        term.weekly_hours_limit = data.weekly_hours_limit
    db.commit(); db.refresh(term)
    return term


@app.post("/group-terms/{term_id}/lock", response_model=schemas.GroupTermOut)
def lock_group_term(term_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    term = db.query(models.GroupTerm).filter_by(id=term_id).first()
    if not term: raise HTTPException(status_code=404, detail="Семестр не найден")
    term.is_locked = True
    db.commit(); db.refresh(term)
    return term

@app.delete("/group-terms/{term_id}")
def delete_group_term(term_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    term = db.query(models.GroupTerm).filter_by(id=term_id).first()
    if not term: raise HTTPException(status_code=404, detail="Семестр не найден")
    if term.is_locked: raise HTTPException(status_code=409, detail="Завершённый семестр нельзя удалить")
    if db.query(models.CoursePlan).filter_by(term_id=term_id).first() or db.query(models.ScheduleEntry).filter_by(term_id=term_id).first():
        raise HTTPException(status_code=409, detail="Семестр используется в учебных планах или расписании")
    db.delete(term); db.commit()
    return {"ok": True}


# ----------------- ПРЕДМЕТЫ -----------------
@app.get("/subjects/", response_model=List[schemas.SubjectOut])
def get_subjects(db: Session = Depends(database.get_db)):
    return db.query(models.Subject).all()


@app.post("/subjects/", response_model=schemas.SubjectOut)
def create_subject(subj: schemas.SubjectCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db_subj = models.Subject(name=subj.name)
    db.add(db_subj)
    db.commit()
    db.refresh(db_subj)
    return db_subj


@app.delete("/subjects/{subject_id}")
def delete_subject(subject_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.query(models.Subject).filter(models.Subject.id == subject_id).delete()
    db.commit()
    return {"ok": True}


# ----------------- УЧЕБНЫЕ ПЛАНЫ -----------------
def normalize_plan_rooms(plan):
    plan.room_name = (plan.room_name or "").strip() or None
    plan.room2_name = (plan.room2_name or "").strip() or None
    if not plan.requires_room:
        plan.room_name = None
        plan.room2_name = None
        return
    if plan.room_name and plan.room_name == plan.room2_name:
        raise HTTPException(status_code=400, detail="Выберите разные кабинеты для дисциплины")


@app.post("/course_plans/", response_model=schemas.CoursePlanOut)
def create_course_plan(plan: schemas.CoursePlanCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    normalize_plan_rooms(plan)
    if plan.term_id:
        term = db.query(models.GroupTerm).filter_by(id=plan.term_id, group_id=plan.group_id).first()
        if not term:
            raise HTTPException(status_code=400, detail="Выбранный семестр не принадлежит этой группе")
        plan.academic_year_id = term.academic_year_id
    db_plan = models.CoursePlan(**plan.model_dump())
    db.add(db_plan)
    db.commit()
    db.refresh(db_plan)
    return db_plan


@app.get("/course_plans/", response_model=List[schemas.CoursePlanOut])
def read_course_plans(skip: int = 0, limit: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    query = db.query(models.CoursePlan)
    if academic_year_id: query = query.filter(models.CoursePlan.academic_year_id == academic_year_id)
    return query.order_by(models.CoursePlan.id).offset(skip).limit(limit).all()


@app.put("/course_plans/{plan_id}", response_model=schemas.CoursePlanOut)
def update_course_plan(plan_id: int, plan_data: schemas.CoursePlanCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    normalize_plan_rooms(plan_data)
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    plan = db.get(models.CoursePlan, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="Учебный план не найден")
    if plan_data.term_id:
        term = db.query(models.GroupTerm).filter_by(id=plan_data.term_id, group_id=plan_data.group_id).first()
        if term is None:
            raise HTTPException(status_code=400, detail="Выбранный семестр не принадлежит этой группе")
        plan_data.academic_year_id = term.academic_year_id
    elif "academic_year_id" not in plan_data.model_fields_set and not plan.term_id:
        plan_data.academic_year_id = plan.academic_year_id
    if plan_scope(plan) != plan_scope(plan_data) and db.query(models.ScheduleEntry).filter_by(plan_id=plan_id).first():
        raise HTTPException(status_code=409, detail="Сначала переназначьте занятия, связанные с этим учебным планом")
    plan.subject_name = plan_data.subject_name
    plan.total_hours = plan_data.total_hours
    plan.max_weekly_hours = plan_data.max_weekly_hours
    plan.group_id = plan_data.group_id
    plan.teacher_id = plan_data.teacher_id
    plan.teacher2_id = plan_data.teacher2_id
    plan.teacher_hours = plan_data.teacher_hours
    plan.teacher2_hours = plan_data.teacher2_hours
    plan.room_name = plan_data.room_name
    plan.room2_name = plan_data.room2_name
    plan.auto_schedule = plan_data.auto_schedule
    plan.requires_room = plan_data.requires_room
    plan.term_id = plan_data.term_id
    plan.academic_year_id = plan_data.academic_year_id
    db.commit()
    db.refresh(plan)
    return plan


@app.delete("/course_plans/{plan_id}")
def delete_course_plan(plan_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    if db.query(models.ScheduleEntry).filter_by(plan_id=plan_id).first():
        raise HTTPException(status_code=409, detail="Сначала переназначьте занятия, связанные с этим учебным планом")
    db.query(models.CoursePlan).filter(models.CoursePlan.id == plan_id).delete()
    db.commit()
    return {"ok": True}


@app.get("/plans-progress/")
def get_plans_progress(group_id: Optional[int] = None, academic_year_id: Optional[int] = None, term_id: Optional[int] = None, as_of: Optional[date] = None, db: Session = Depends(database.get_db)):
    as_of = as_of or date.today()
    query = db.query(models.CoursePlan)
    if group_id: query = query.filter(models.CoursePlan.group_id == group_id)
    if term_id: query = query.filter(models.CoursePlan.term_id == term_id)
    candidates = query.all()
    plans = [plan for plan in candidates if not academic_year_id or plan.academic_year_id == academic_year_id]
    assignments = PlanAssignments(candidates)
    entries_by_plan = defaultdict(list)
    ambiguous_hours = Counter()
    for entry in schedule_entries_for_plans(db, plans).yield_per(500):
        plan = assignments.for_entry(entry)
        if plan is not None:
            entries_by_plan[plan.id].append(entry)
        elif len(assignments.by_scope.get(plan_scope(entry), ())) > 1:
            ambiguous_hours[plan_scope(entry)] += 1
    groups_dict = {g.id: g.number for g in db.query(models.Group).all()}
    teachers_dict = {t.id: t.name for t in db.query(models.Teacher).all()}
    years = {year.id: year for year in db.query(models.AcademicYear).all()}

    result = []
    for p in plans:
        entries = entries_by_plan[p.id]
        actual_count = len(entries)
        completed_count = future_count = undated_count = 0
        for entry in entries:
            entry_date = entry.schedule_date
            year = years.get(entry.academic_year_id)
            if entry_date is None and year and entry.week_number and entry.day_of_week:
                entry_date = solver.calendar_date_for_slot(year, entry.week_number, entry.day_of_week - 1)
            if entry_date is None:
                undated_count += 1
            elif entry_date <= as_of:
                completed_count += 1
            else:
                future_count += 1

        percentage = round((actual_count / p.total_hours * 100), 1) if p.total_hours > 0 else 0
        term = db.query(models.GroupTerm).filter_by(id=p.term_id).first() if p.term_id else None
        result.append({
            "plan_id": p.id, "group_id": p.group_id, "group_number": groups_dict.get(p.group_id, str(p.group_id)),
            "subject_name": p.subject_name,
            "teacher_name": teachers_dict.get(p.teacher_id) or teachers_dict.get(p.teacher2_id, "Не назначен"),
            "teacher2_name": (
                teachers_dict.get(p.teacher2_id)
                if p.teacher_id and p.teacher2_id and p.teacher2_id != p.teacher_id
                else None
            ),
            "total_hours": p.total_hours, "scheduled_hours": actual_count, "diff": actual_count - p.total_hours,
            "completed_hours": completed_count, "future_hours": future_count, "undated_hours": undated_count,
            "ambiguous_hours": ambiguous_hours[plan_scope(p)],
            "percentage": min(percentage, 100.0), "raw_percentage": percentage,
            "term_id": p.term_id, "term_name": term.name if term else "Семестр не указан"
        })
    return result


@app.get("/curator-hours/", response_model=List[schemas.CuratorHourOut])
def read_curator_hours(_: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    return db.query(models.CuratorHour).filter(models.CuratorHour.is_active.is_(True), common_curator_hour_filter()).order_by(models.CuratorHour.day_of_week, models.CuratorHour.time_slot).all()


@app.get("/group-curator-hour-overrides/", response_model=List[schemas.GroupCuratorHourOverrideOut])
def read_group_curator_hour_overrides(group_id: int, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    return db.query(models.GroupCuratorHourOverride).filter_by(group_id=group_id).all()


@app.put("/group-curator-hour-overrides/{group_id}/{curator_hour_id}", response_model=schemas.GroupCuratorHourOverrideOut)
def save_group_curator_hour_override(group_id: int, curator_hour_id: int, data: schemas.GroupCuratorHourOverrideCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter_by(id=group_id).first()
    hour = db.query(models.CuratorHour).filter(
        models.CuratorHour.id == curator_hour_id,
        models.CuratorHour.is_active.is_(True),
        common_curator_hour_filter(),
    ).first()
    if not group or not hour:
        raise HTTPException(status_code=404, detail="Группа или общий час не найдены")
    if data.schedule_date.isoweekday() != hour.day_of_week:
        raise HTTPException(status_code=400, detail="Дата не соответствует дню этого часа")
    room_name = (data.room_name or "").strip() or None
    term = db.query(models.GroupTerm).filter(
        models.GroupTerm.group_id == group_id,
        models.GroupTerm.start_date <= data.schedule_date,
        models.GroupTerm.end_date >= data.schedule_date,
        models.GroupTerm.is_active.is_(True),
    ).first()
    if not term:
        raise HTTPException(status_code=409, detail="Дата находится вне семестра группы")
    ensure_week_editable(group_id, calendar_week_for_date(
        db.query(models.AcademicYear).filter_by(id=term.academic_year_id).one().start_date, data.schedule_date
    ), term.academic_year_id, db)
    validate_curator_override_conflicts(
        db, group_id, hour, term.academic_year_id, data.schedule_date,
        data.teacher_id, room_name, data.is_hidden,
    )
    item = db.query(models.GroupCuratorHourOverride).filter_by(
        group_id=group_id, curator_hour_id=curator_hour_id, schedule_date=data.schedule_date
    ).first()
    if not item:
        item = models.GroupCuratorHourOverride(group_id=group_id, curator_hour_id=curator_hour_id, schedule_date=data.schedule_date)
        db.add(item)
    item.teacher_id = data.teacher_id
    item.room_name = room_name
    item.is_hidden = data.is_hidden
    db.commit(); db.refresh(item)
    return item


@app.post("/curator-hours/{curator_hour_id}/hide-for-all")
def hide_curator_hour_for_all_groups(curator_hour_id: int, schedule_date: date, academic_year_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    """Hide one occurrence of a common curator hour for every group."""
    hour = db.query(models.CuratorHour).filter(
        models.CuratorHour.id == curator_hour_id,
        models.CuratorHour.is_active.is_(True),
        common_curator_hour_filter(),
    ).first()
    if not hour:
        raise HTTPException(status_code=404, detail="Общий кураторский час не найден")
    if schedule_date.isoweekday() != hour.day_of_week:
        raise HTTPException(status_code=400, detail="Дата не соответствует дню этого часа")

    group_ids = [group_id for group_id, in db.query(models.Group.id).all()]
    year = db.query(models.AcademicYear).filter_by(id=academic_year_id).first()
    if not year:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    week_number = calendar_week_for_date(year.start_date, schedule_date)
    for group_id in group_ids:
        ensure_week_editable(group_id, week_number, academic_year_id, db)
    overrides = {
        item.group_id: item
        for item in db.query(models.GroupCuratorHourOverride).filter_by(
            curator_hour_id=curator_hour_id, schedule_date=schedule_date
        ).all()
    }
    for group_id in group_ids:
        item = overrides.get(group_id)
        if not item:
            item = models.GroupCuratorHourOverride(
                group_id=group_id,
                curator_hour_id=curator_hour_id,
                schedule_date=schedule_date,
            )
            db.add(item)
        item.is_hidden = True
    db.commit()
    return {"ok": True, "hidden_for_groups": len(group_ids)}


@app.post("/curator-hours/", response_model=schemas.CuratorHourOut)
def create_curator_hour(data: schemas.CuratorHourCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if not 1 <= data.day_of_week <= 6 or not 1 <= data.time_slot <= 12 or data.duration not in (1, 2):
        raise HTTPException(status_code=400, detail="Выберите корректный день, урок и длительность 1 или 2 урока")
    if data.duration == 2 and data.time_slot == 12:
        raise HTTPException(status_code=400, detail="Для двух уроков нужен не последний слот")
    group_id = data.group_id
    is_common = group_id is None
    if data.hour_type not in {"curator", "information"}:
        raise HTTPException(status_code=400, detail="Неизвестный тип часа")
    if not is_common and not db.query(models.Group).filter_by(id=group_id).first():
        raise HTTPException(status_code=404, detail="Группа не найдена")
    if not is_common and data.teacher_id is None:
        raise HTTPException(status_code=400, detail="Для группового кураторского часа выберите куратора")
    if not is_common and not (data.room_name or "").strip():
        raise HTTPException(status_code=400, detail="Для группового кураторского часа выберите кабинет")
    for slot in range(data.time_slot, data.time_slot + data.duration):
        exists = db.query(models.CuratorHour).filter(
            common_curator_hour_filter() if is_common else or_(common_curator_hour_filter(), models.CuratorHour.group_id == group_id),
            models.CuratorHour.day_of_week == data.day_of_week,
            models.CuratorHour.is_active.is_(True),
            models.CuratorHour.time_slot <= slot,
            models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
        ).first()
        if exists:
            raise HTTPException(status_code=409, detail="Этот слот уже занят кураторским часом")
        if not is_common:
            same_time = db.query(models.CuratorHour).filter(
                models.CuratorHour.group_id != group_id,
                models.CuratorHour.group_id.is_not(None),
                models.CuratorHour.day_of_week == data.day_of_week,
                models.CuratorHour.time_slot <= slot,
                models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
                models.CuratorHour.is_active.is_(True),
            ).all()
            if any(item.teacher_id == data.teacher_id for item in same_time):
                raise HTTPException(status_code=409, detail="Этот куратор уже занят в это время")
            if any(item.room_name and data.room_name and item.room_name.strip() == data.room_name.strip() for item in same_time):
                raise HTTPException(status_code=409, detail="Этот кабинет уже занят кураторским часом")
    payload = data.model_dump(exclude={"group_id"})
    if payload.get("room_name"):
        payload["room_name"] = payload["room_name"].strip()
    item = models.CuratorHour(**payload, group_id=group_id)
    db.add(item); db.commit(); db.refresh(item)
    return item


@app.put("/curator-hours/{item_id}", response_model=schemas.CuratorHourOut)
def update_curator_hour(item_id: int, data: schemas.CuratorHourCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    item = db.query(models.CuratorHour).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Кураторский час не найден")
    group_id = data.group_id if data.group_id is not None else item.group_id
    is_common = group_id is None
    if data.hour_type not in {"curator", "information"}:
        raise HTTPException(status_code=400, detail="Неизвестный тип часа")
    if not is_common and (data.teacher_id is None or not (data.room_name or "").strip()):
        raise HTTPException(status_code=400, detail="Для группового кураторского часа выберите куратора и кабинет")
    for slot in range(data.time_slot, data.time_slot + data.duration):
        exists = db.query(models.CuratorHour).filter(
            models.CuratorHour.id != item_id,
            common_curator_hour_filter() if is_common else or_(common_curator_hour_filter(), models.CuratorHour.group_id == group_id),
            models.CuratorHour.day_of_week == data.day_of_week,
            models.CuratorHour.is_active.is_(True),
            models.CuratorHour.time_slot <= slot,
            models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
        ).first()
        if exists:
            raise HTTPException(status_code=409, detail="Этот слот уже занят кураторским часом")
        if not is_common:
            same_time = db.query(models.CuratorHour).filter(
                models.CuratorHour.id != item_id,
                models.CuratorHour.group_id.is_not(None),
                models.CuratorHour.day_of_week == data.day_of_week,
                models.CuratorHour.time_slot <= slot,
                models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
                models.CuratorHour.is_active.is_(True),
            ).all()
            if any(other.teacher_id == data.teacher_id for other in same_time):
                raise HTTPException(status_code=409, detail="Этот куратор уже занят в это время")
            if any(other.room_name and data.room_name and other.room_name.strip() == data.room_name.strip() for other in same_time):
                raise HTTPException(status_code=409, detail="Этот кабинет уже занят кураторским часом")
    for key, value in data.model_dump(exclude={"group_id"}).items():
        setattr(item, key, value.strip() if key == "room_name" and value else value)
    item.group_id = group_id
    db.commit(); db.refresh(item)
    return item


@app.delete("/curator-hours/{item_id}")
def delete_curator_hour(item_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    item = db.query(models.CuratorHour).filter_by(id=item_id).first()
    if not item: raise HTTPException(status_code=404, detail="Кураторский час не найден")
    if db.query(models.GroupCuratorHourOverride).filter_by(curator_hour_id=item_id).first():
        raise HTTPException(status_code=409, detail="Для этого часа сохранены изменения по группам")
    db.delete(item); db.commit(); return {"ok": True}


# ----------------- АРХИВЫ И ГЕНЕРАЦИЯ -----------------
@app.get("/archived-weeks/status")
def get_archive_status(group_id: int, week_number: int, academic_year_id: int, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    record = db.query(models.ArchivedWeek).filter_by(
        group_id=group_id, week_number=week_number, academic_year_id=academic_year_id
    ).first()
    return {"is_archived": record.is_archived if record else False}

@app.get("/archived-weeks/status-all")
def get_archive_status_all(week_number: int, academic_year_id: int, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    """Return whether the selected week is locked for every current group."""
    group_ids = [row[0] for row in db.query(models.Group.id).all()]
    if not group_ids:
        return {"is_archived": False, "archived_count": 0, "total_groups": 0}
    archived_count = db.query(models.ArchivedWeek).filter(
        models.ArchivedWeek.week_number == week_number,
        models.ArchivedWeek.academic_year_id == academic_year_id,
        models.ArchivedWeek.group_id.in_(group_ids),
        models.ArchivedWeek.is_archived.is_(True),
    ).count()
    return {"is_archived": archived_count == len(group_ids), "archived_count": archived_count, "total_groups": len(group_ids)}

@app.post("/archived-weeks/toggle")
def toggle_archive(data: schemas.ArchivedWeekToggle, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if not db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first():
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    record = db.query(models.ArchivedWeek).filter_by(
        group_id=data.group_id, week_number=data.week_number, academic_year_id=data.academic_year_id
    ).first()
    if record: record.is_archived = not record.is_archived
    else: db.add(models.ArchivedWeek(group_id=data.group_id, week_number=data.week_number, academic_year_id=data.academic_year_id, is_archived=True))
    db.commit()
    return {"is_archived": record.is_archived if record else True}

def ensure_week_editable(group_id: int, week_number: int, academic_year_id: Optional[int], db: Session):
    if academic_year_id is None:
        raise HTTPException(status_code=400, detail="Для изменения расписания укажите учебный год")
    record = db.query(models.ArchivedWeek).filter_by(
        group_id=group_id, week_number=week_number, academic_year_id=academic_year_id
    ).first()
    if record and record.is_archived:
        raise HTTPException(status_code=423, detail="Эта неделя заблокирована для изменений")

@app.post("/archived-weeks/toggle-all")
def toggle_archive_all(data: schemas.ArchivedWeekAllToggle, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    """Lock/unlock one week for every group atomically."""
    group_ids = [row[0] for row in db.query(models.Group.id).all()]
    if not group_ids:
        return {"is_archived": False, "archived_count": 0, "total_groups": 0}
    records = db.query(models.ArchivedWeek).filter(
        models.ArchivedWeek.week_number == data.week_number,
        models.ArchivedWeek.academic_year_id == data.academic_year_id,
        models.ArchivedWeek.group_id.in_(group_ids),
    ).all()
    by_group = {record.group_id: record for record in records}
    all_archived = all(by_group.get(group_id) and by_group[group_id].is_archived for group_id in group_ids)
    target_state = not all_archived
    for group_id in group_ids:
        record = by_group.get(group_id)
        if record:
            record.is_archived = target_state
        else:
            db.add(models.ArchivedWeek(group_id=group_id, week_number=data.week_number, academic_year_id=data.academic_year_id, is_archived=target_state))
    db.commit()
    return {"is_archived": target_state, "archived_count": len(group_ids) if target_state else 0, "total_groups": len(group_ids)}

generation_lock = threading.Lock()
generation_controls: dict[int, tuple[int, solver.GenerationControl]] = {}


def acquire_generation_lock(db: Session) -> ExitStack | None:
    with ExitStack() as stack:
        if not generation_lock.acquire(blocking=False):
            return None
        stack.callback(generation_lock.release)

        url = db.get_bind().url
        if url.get_backend_name() == "sqlite" and url.database not in (None, "", ":memory:"):
            import fcntl

            # The file descriptor stays locked from job creation through the
            # final commit, even if another API process starts in that window.
            database_path = Path(url.database).resolve()
            lock_path = database_path.with_name(f".{database_path.name}.generation.lock")
            lock = stack.enter_context(lock_path.open("ab"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
        return stack.pop_all()


def interrupt_unfinished_generation_jobs(db: Session) -> None:
    """Reconcile the job history only while holding the generation lock."""
    db.query(models.GenerationJob).filter(models.GenerationJob.status.in_(("queued", "running"))).update(
        {
            "status": "interrupted",
            "message": "Генерация прервана до завершения.",
            "finished_at": utc_now(),
        },
        synchronize_session=False,
    )


def create_generation_job(db: Session, term_number: Optional[int], user_id: Optional[int]) -> models.GenerationJob:
    interrupt_unfinished_generation_jobs(db)
    job = models.GenerationJob(
        term_number=term_number, status="queued", created_by=user_id,
        created_at=utc_now(), completed=0, total=0,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def finish_generation_job(job: models.GenerationJob, status: str, message: str) -> None:
    job.status = status
    job.message = message
    job.finished_at = utc_now()


@app.get("/generate_schedule/preflight")
def generation_preflight(term_number: Optional[int] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, group_ids: Annotated[list[int] | None, Query()] = None, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if term_number is not None and term_number < 1:
        raise HTTPException(status_code=400, detail="Укажите положительный номер семестра")
    try:
        prepared = solver.prepare_generation(db, term_number, academic_year_id, start_date, end_date, group_ids)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {
        "ready": prepared.ready, "can_force": prepared.can_force, "checks": prepared.checks,
        "max_daily_lessons": solver.MAX_LESSONS_PER_DAY,
        "eligible_group_ids": sorted({term.group_id for term in prepared.terms}),
    }


@app.get("/generation-jobs")
def read_generation_jobs(limit: int = 20, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    limit = max(1, min(100, limit))
    rows = db.query(models.GenerationJob).order_by(models.GenerationJob.id.desc()).limit(limit).all()
    return [{"id": row.id, "term_number": row.term_number, "status": row.status, "completed": row.completed, "total": row.total, "message": row.message, "created_at": row.created_at, "started_at": row.started_at, "finished_at": row.finished_at} for row in rows]


@app.get("/audit-logs")
def read_audit_logs(limit: int = 100, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    limit = max(1, min(500, limit))
    rows = db.query(models.AuditLog).order_by(models.AuditLog.id.desc()).limit(limit).all()
    user_ids = {row.user_id for row in rows if row.user_id}
    users = {user.id: user.login for user in db.query(models.User).filter(models.User.id.in_(user_ids)).all()} if user_ids else {}
    return [{"id": row.id, "user": users.get(row.user_id, "система"), "action": row.action, "method": row.method, "path": row.path, "status_code": row.status_code, "entity_type": row.entity_type, "entity_id": row.entity_id, "details": row.details, "created_at": row.created_at} for row in rows]


@app.post("/generate_schedule/", response_model=schemas.GenerateResponse)
def trigger_generation(approve_adjustments: bool = False, force: bool = False, term_number: Optional[int] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, group_ids: Annotated[list[int] | None, Query()] = None, current: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if term_number is not None and term_number < 1:
        raise HTTPException(status_code=400, detail="Укажите положительный номер семестра")
    lock = acquire_generation_lock(db)
    if lock is None:
        raise HTTPException(status_code=409, detail="Генерация уже выполняется")
    job = None
    result_recorded = False
    try:
        job = create_generation_job(db, term_number, current.id)
        job.status = "running"; job.started_at = utc_now(); db.commit()
        success, msg = solver.trigger_global_generation(db, approve_adjustments=approve_adjustments, term_number=term_number, academic_year_id=academic_year_id, start_date=start_date, end_date=end_date, group_ids=group_ids, force=force)
        if not success:
            db.rollback()
        finish_generation_job(job, "completed" if success else "failed", msg)
        db.commit()
        result_recorded = True
        if not success:
            raise HTTPException(status_code=400, detail=msg)
        return {"status": "success", "message": msg}
    except Exception:
        db.rollback()
        if job is not None and not result_recorded:
            try:
                failed_job = db.query(models.GenerationJob).filter_by(id=job.id).first()
                if failed_job:
                    finish_generation_job(failed_job, "failed", "Ошибка генерации расписания")
                    db.commit()
            except Exception:
                db.rollback()
                logging.exception("Failed to record schedule generation failure")
        raise
    finally:
        lock.close()


@app.post("/generation-jobs/{job_id}/cancel")
def cancel_generation(job_id: int, current: models.User = Depends(require_admin)):
    active = generation_controls.get(job_id)
    if active is None:
        raise HTTPException(status_code=409, detail="Эта генерация уже завершилась или недоступна для отмены.")
    owner_id, control = active
    if current.id != owner_id and not is_owner(current):
        raise HTTPException(status_code=403, detail="Отменить расчёт может его автор или владелец сайта.")
    if not control.request_cancel():
        raise HTTPException(status_code=409, detail="Расчёт уже завершился.")
    return {"cancel_requested": True}


@app.post("/generate_schedule/stream")
def stream_generation(
    term_number: Optional[int] = None, academic_year_id: Optional[int] = None,
    start_date: Optional[date] = None, end_date: Optional[date] = None,
    group_ids: Annotated[list[int] | None, Query()] = None, force: bool = False,
    settings: list[schemas.GroupScheduleSetting] | None = None,
    current: models.User = Depends(require_admin), db: Session = Depends(database.get_db),
):
    if term_number is not None and term_number < 1:
        raise HTTPException(status_code=400, detail="Укажите положительный номер семестра")
    if settings:
        ids = {setting.group_id for setting in settings}
        if len(ids) != len(settings):
            raise HTTPException(status_code=400, detail="Группа указана несколько раз")
        if start_date is not None or end_date is not None:
            raise HTTPException(status_code=400, detail="При генерации по датам настройки групп не меняются.")
    lock = acquire_generation_lock(db)
    if lock is None:
        raise HTTPException(status_code=409, detail="Генерация уже выполняется")
    try:
        owner_id = current.id
        job = create_generation_job(db, term_number, owner_id)
        job_id = job.id
    except Exception:
        try:
            db.rollback()
        finally:
            lock.close()
        raise

    control = solver.GenerationControl()
    generation_controls[job_id] = (owner_id, control)
    updates = queue.Queue()
    progress_state = [0, 0]

    def run_generation():
        worker_db = None
        result = {"type": "result", "ok": False, "message": "Ошибка генерации расписания"}
        try:
            worker_db = database.SessionLocal()
            row = worker_db.get(models.GenerationJob, job_id)
            row.status = "running"
            row.started_at = utc_now()
            worker_db.commit()
            record_request_audit(owner_id, "POST", "/generate_schedule/stream", 200)

            def report(completed, total):
                progress_state[:] = [completed, total]
                updates.put({"type": "progress", "completed": completed, "total": total})

            success, message = solver.trigger_global_generation(
                worker_db, term_number=term_number, progress=report, academic_year_id=academic_year_id,
                start_date=start_date, end_date=end_date, group_ids=group_ids, force=force,
                control=control, group_settings=settings,
            )
            cancelled = False
            if success:
                # The job result and the generated lessons become visible together.
                finish_generation_job(row, "completed", message)
                row.completed, row.total = progress_state
                success = control.commit(worker_db)
            if not success:
                cancelled = control.finish()
                if cancelled:
                    message = solver.CANCELLED_GENERATION
                worker_db.rollback()
                finish_generation_job(row, "cancelled" if cancelled else "failed", message)
                row.completed, row.total = progress_state
                worker_db.commit()
            result = {"type": "result", "ok": success, "cancelled": cancelled, "message": message}
        except Exception:
            control.finish()
            logging.exception("Schedule generation failed")
            if worker_db is not None:
                try:
                    worker_db.rollback()
                    row = worker_db.get(models.GenerationJob, job_id)
                    if row:
                        finish_generation_job(row, "failed", result["message"])
                        worker_db.commit()
                except Exception:
                    logging.exception("Failed to record schedule generation failure")
        finally:
            try:
                if worker_db is not None:
                    worker_db.close()
            finally:
                generation_controls.pop(job_id, None)
                lock.close()
                updates.put(result)

    def events():
        while True:
            update = updates.get()
            yield json.dumps(update, ensure_ascii=False) + "\n"
            if update["type"] == "result":
                break

    updates.put({"type": "job", "job_id": job_id})
    try:
        threading.Thread(target=run_generation, name="elunavi-generation", daemon=True).start()
    except Exception:
        try:
            job.status = "failed"
            job.message, job.finished_at = "Не удалось запустить генерацию", utc_now()
            db.commit()
        except Exception:
            logging.exception("Failed to record schedule generation startup failure")
        finally:
            generation_controls.pop(job_id, None)
            lock.close()
        raise
    return StreamingResponse(events(), media_type="application/x-ndjson", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ----------------- РАСПИСАНИЕ И СТАТУСЫ -----------------
@app.get("/schedule/", response_model=List[schemas.ScheduleEntryOut])
def get_schedule(group_id: Optional[int] = None, week_number: int = 1, term_id: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    query = db.query(models.ScheduleEntry).filter(models.ScheduleEntry.week_number == week_number)
    if group_id: query = query.filter(models.ScheduleEntry.group_id == group_id)
    if term_id: query = query.filter(models.ScheduleEntry.term_id == term_id)
    if academic_year_id: query = query.filter(models.ScheduleEntry.academic_year_id == academic_year_id)
    entries = query.order_by(models.ScheduleEntry.day_of_week, models.ScheduleEntry.time_slot).all()
    legacy_groups = {entry.group_id for entry in entries if entry.plan_id is None}
    if not legacy_groups:
        return entries
    plans = db.query(models.CoursePlan).filter(models.CoursePlan.group_id.in_(legacy_groups)).all()
    assignments = PlanAssignments(plans)
    result = []
    for entry in entries:
        out = schemas.ScheduleEntryOut.model_validate(entry)
        if out.plan_id is None:
            plan = assignments.for_entry(entry)
            if plan is not None:
                out.plan_id = plan.id
        result.append(out)
    return result


def schedule_delete_candidates(db: Session, scope: schemas.ScheduleDeleteScope):
    year = db.get(models.AcademicYear, scope.academic_year_id)
    if not year:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    try:
        date_range = solver.generation_date_range(year, scope.start_date, scope.end_date)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    entry = models.ScheduleEntry
    # A legacy row can be attached to the year via its period.
    year_terms = db.query(models.GroupTerm).filter_by(academic_year_id=year.id).all()
    query = db.query(entry).filter(or_(
        entry.academic_year_id == year.id,
        entry.academic_year_id.is_(None) & entry.term_id.in_([term.id for term in year_terms]),
    ))
    if scope.group_ids is not None:
        query = query.filter(entry.group_id.in_(scope.group_ids))
    if scope.term_number is not None:
        query = query.filter(entry.term_id.in_([term.id for term in year_terms if term.term_number == scope.term_number]))
    if scope.mode != "all":
        query = query.filter(entry.is_generated.is_(scope.mode == "generated"))
    if date_range:
        start, end = date_range
        query = query.filter(or_(entry.schedule_date.between(start, end), entry.schedule_date.is_(None)))

    archived = solver.archived_generation_weeks(db, year)
    locked_terms = {term.id for term in year_terms if term.is_locked}
    candidates = []
    for row in query.order_by(entry.id):
        day = row.schedule_date
        if day is None and row.week_number and row.day_of_week:
            day = solver.calendar_date_for_slot(year, row.week_number, row.day_of_week - 1)
        if date_range and (day is None or not date_range[0] <= day <= date_range[1]):
            continue
        protection = None
        if (row.group_id, row.week_number) in archived:
            protection = "archive"
        elif row.term_id in locked_terms:
            protection = "period"
        candidates.append((row, day, protection))
    return candidates


def schedule_delete_preview_token(candidates):
    columns = models.ScheduleEntry.__table__.columns.keys()
    snapshot = [([getattr(row, name) for name in columns], day, protection)
                for row, day, protection in candidates]
    return sha256(json.dumps(snapshot, default=str).encode()).hexdigest()


@app.post("/schedule/generated-delete/preview")
def preview_schedule_deletion(
    data: schemas.ScheduleDeletePreviewRequest,
    _: models.User = Depends(require_admin),
    db: Session = Depends(database.get_db),
):
    candidates = schedule_delete_candidates(db, data)
    protected = sum(protection is not None for _, _, protection in candidates)
    result = {
        "deletable": len(candidates) - protected,
        "protected": protected,
        "total": len(candidates),
        "preview_token": schedule_delete_preview_token(candidates),
    }
    if data.entry_offset is not None:
        group_numbers = dict(db.query(models.Group.id, models.Group.number).all())
        ordered = sorted(candidates, key=lambda item: (
            item[1] or date.max, group_numbers.get(item[0].group_id) or 0, item[0].time_slot or 0,
        ))
        result["entries"] = [
            {"id": row.id, "date": day, "group_number": group_numbers.get(row.group_id),
             "subject_name": row.subject_name, "time_slot": row.time_slot,
             "is_generated": row.is_generated, "protected": protection is not None}
            for row, day, protection in ordered[data.entry_offset:data.entry_offset + 60]
        ]
    return result


@app.post("/schedule/generated-delete")
def delete_generated_schedule(
    data: schemas.GeneratedScheduleDeleteRequest,
    current: models.User = Depends(require_admin),
    db: Session = Depends(database.get_db),
):
    if not verify_password(data.password, current.password_hash):
        raise HTTPException(status_code=401, detail="Неверный пароль текущего аккаунта")
    if not generation_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Дождитесь завершения генерации расписания.")
    try:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().execute(text("BEGIN IMMEDIATE"))
        candidates = schedule_delete_candidates(db, data)
        if data.preview_token is not None and not hmac.compare_digest(
            data.preview_token, schedule_delete_preview_token(candidates)
        ):
            raise HTTPException(status_code=409, detail="Расписание изменилось. Повторите удаление, чтобы проверить актуальный список.")
        if data.entry_ids is not None:
            selected = set(data.entry_ids)
            candidates = [(row, day, protection) for row, day, protection in candidates if row.id in selected]
            if len(candidates) != len(selected) or any(protection for _, _, protection in candidates):
                raise HTTPException(status_code=409, detail="Некоторые выбранные занятия недоступны для удаления. Обновите список.")
        deleted = skipped_archived = skipped_locked = 0
        for row, _, protection in candidates:
            if protection == "archive":
                skipped_archived += 1
            elif protection == "period":
                skipped_locked += 1
            else:
                db.delete(row)
                deleted += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        generation_lock.release()
    return {"ok": True, "deleted": deleted, "skipped_archived": skipped_archived, "skipped_locked": skipped_locked}


def slot_teacher_subjects(entries):
    subjects_by_teacher = {}
    for entry in entries:
        for teacher_id in (entry.teacher_id, entry.teacher2_id):
            if teacher_id:
                subjects_by_teacher.setdefault(teacher_id, set()).add(entry.subject_name)
    return subjects_by_teacher


@app.get("/schedule/available-options")
def get_schedule_available_options(group_id: int, term_id: int, week_number: int, day_of_week: int, time_slot: int, exclude_entry_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    term = db.query(models.GroupTerm).filter_by(id=term_id, group_id=group_id).first()
    if not term or not 1 <= day_of_week <= 6 or not 1 <= time_slot <= 12:
        raise HTTPException(status_code=400, detail="Укажите группу, семестр, день и урок")
    year = db.query(models.AcademicYear).filter_by(id=term.academic_year_id).first()
    if not year:
        raise HTTPException(status_code=400, detail="Учебный год не найден")
    target_date = solver.calendar_date_for_slot(year, week_number, day_of_week - 1)
    group = db.query(models.Group).filter_by(id=group_id).first()
    if (not group or not group_has_classes_on_date(db, group_id, term.academic_year_id, target_date)
            or target_date < term.start_date or target_date > term.end_date
            or (day_of_week == 6 and not group.has_saturday)
            or db.query(models.AcademicDayOff).filter_by(academic_year_id=term.academic_year_id, day_date=target_date).first()
            or db.query(models.GroupBreakDay).filter_by(group_id=group_id, academic_year_id=term.academic_year_id, day_date=target_date).first()):
        return {"plans": [], "teachers": [], "rooms": []}
    entries = db.query(models.ScheduleEntry).filter(
        models.ScheduleEntry.academic_year_id == term.academic_year_id,
        models.ScheduleEntry.week_number == week_number,
        models.ScheduleEntry.day_of_week == day_of_week,
        models.ScheduleEntry.time_slot == time_slot,
    ).all()
    entries = [entry for entry in entries if entry.id != exclude_entry_id]
    if any(entry.group_id == group_id for entry in entries):
        return {"plans": [], "teachers": [], "rooms": []}
    teacher_subjects = slot_teacher_subjects(entries)
    curator_teachers = set()
    room_occupancy = {}
    for entry in entries:
        for room_name in entry_room_names(entry):
            if room_name != "Без кабинета":
                room_occupancy[room_name] = room_occupancy.get(room_name, 0) + 1
    hours = db.query(models.CuratorHour).filter(
        models.CuratorHour.is_active.is_(True),
        models.CuratorHour.day_of_week == day_of_week,
        models.CuratorHour.time_slot <= time_slot,
        models.CuratorHour.time_slot + models.CuratorHour.duration > time_slot,
    ).all()
    overrides = {
        (item.group_id, item.curator_hour_id): item
        for item in db.query(models.GroupCuratorHourOverride).filter_by(schedule_date=target_date).all()
    }
    groups = db.query(models.Group).all()
    for hour in hours:
        targets = [group for group in groups if group.id == hour.group_id] if hour.group_id else groups
        for group in targets:
            if not group_has_classes_on_date(db, group.id, term.academic_year_id, target_date):
                continue
            override = overrides.get((group.id, hour.id))
            if override and override.is_hidden:
                continue
            if group.id == group_id:
                return {"plans": [], "teachers": [], "rooms": []}
            teacher_id = override.teacher_id if override and override.teacher_id is not None else (hour.teacher_id or group.curator_teacher_id)
            room = override.room_name if override and override.room_name is not None else (hour.room_name or group.curator_room_name)
            if teacher_id:
                curator_teachers.add(teacher_id)
            if room:
                room_name = room.strip()
                if room_name != "Без кабинета":
                    room_occupancy[room_name] = room_occupancy.get(room_name, 0) + 1
    working_teacher_ids = {
        teacher.id for teacher in db.query(models.Teacher).filter_by(is_active=True).all()
        if teacher.id not in curator_teachers and teacher_works_on_day(teacher, day_of_week)
        and not teacher_is_on_vacation(teacher, week_number)
        and not is_teacher_on_date_vacation(teacher.id, term.academic_year_id, target_date, db)
    }
    teacher_ids = working_teacher_ids - teacher_subjects.keys()
    room_capacities = {
        room.name.strip(): max(1, int(room.max_simultaneous_groups or 1))
        for room in db.query(models.Room).all()
    }
    plans = db.query(models.CoursePlan).filter_by(group_id=group_id, term_id=term_id).all()
    available_plans = [
        plan.id for plan in plans
        if all(teacher_id in teacher_ids for teacher_id in (plan.teacher_id, plan.teacher2_id) if teacher_id)
        and (
            not plan.requires_room
            or all(
                room_occupancy.get(room, 0) < room_capacities.get(room, 1)
                for room in entry_room_names(plan) if room != "Без кабинета"
            )
        )
    ]
    overlap_plans = {}
    for plan in plans:
        assigned_teachers = {teacher_id for teacher_id in (plan.teacher_id, plan.teacher2_id) if teacher_id}
        if not assigned_teachers <= working_teacher_ids:
            continue
        busy_teachers = assigned_teachers & teacher_subjects.keys()
        if busy_teachers and all(teacher_subjects[teacher_id] == {plan.subject_name} for teacher_id in busy_teachers):
            overlap_plans[plan.id] = sorted(busy_teachers)
    available_rooms = [
        room.name for room in db.query(models.Room).all()
        if room_occupancy.get(room.name.strip(), 0) < max(1, int(room.max_simultaneous_groups or 1))
    ]
    if "Без кабинета" not in available_rooms:
        available_rooms.append("Без кабинета")
    return {"plans": available_plans, "teachers": sorted(teacher_ids), "rooms": available_rooms, "overlap_plans": overlap_plans}


fit_pdf_cell = PdfService.fit_cell


def build_schedule_pdf(db: Session, week_number: int, day: Optional[int] = None, schedule_date: Optional[date] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, group_number: Optional[int] = None):
    PdfService.register_schedule_fonts()
    group_query = db.query(models.Group)
    if group_number is not None:
        group_query = group_query.filter(models.Group.number == group_number)
    group_records = {group.id: group for group in group_query.all()}
    if group_number is not None and not group_records:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    group_numbers = {group_id: group.number for group_id, group in group_records.items()}
    teachers = {teacher.id: teacher.name for teacher in db.query(models.Teacher).all()}
    year = db.query(models.AcademicYear).filter_by(id=academic_year_id).first() if academic_year_id else db.query(models.AcademicYear).filter_by(is_active=True).first()
    academic_year_id = year.id if year else academic_year_id
    curator_hours = db.query(models.CuratorHour).filter(models.CuratorHour.is_active.is_(True), common_curator_hour_filter()).all()
    curator_overrides = {
        (item.group_id, item.curator_hour_id, item.schedule_date): item
        for item in db.query(models.GroupCuratorHourOverride).all()
    }
    query = db.query(models.ScheduleEntry)
    if start_date and end_date:
        query = query.filter(models.ScheduleEntry.schedule_date >= start_date, models.ScheduleEntry.schedule_date <= end_date)
    else:
        query = query.filter(models.ScheduleEntry.week_number == week_number)
    if academic_year_id:
        query = query.filter(models.ScheduleEntry.academic_year_id == academic_year_id)
    if day is not None:
        query = query.filter(models.ScheduleEntry.day_of_week == day)
    if group_number is not None:
        query = query.filter(models.ScheduleEntry.group_id.in_(group_records))
    entries = query.order_by(
        models.ScheduleEntry.day_of_week,
        models.ScheduleEntry.group_id,
        models.ScheduleEntry.time_slot,
    ).all()
    available_days = {entry.day_of_week for entry in entries}
    available_days.update(item.day_of_week for item in curator_hours)
    if start_date and end_date:
        range_dates, cursor = [], start_date
        while cursor <= end_date:
            if cursor.isoweekday() <= 6: range_dates.append((cursor.isoweekday(), cursor))
            cursor += timedelta(days=1)
        render_days = range_dates
    else:
        render_days = [(item, None) for item in ([day] if day else sorted(available_days) or list(range(1, 6)))]
    day_names = ["ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ", "ПЯТНИЦА", "СУББОТА"]
    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=8 * mm,
        rightMargin=8 * mm,
        topMargin=9 * mm,
        bottomMargin=9 * mm,
    )
    title = ParagraphStyle("PdfTitle", fontName="ScheduleFont", fontSize=16, leading=19, alignment=1, textColor=colors.HexColor("#0f172a"), spaceAfter=2)
    subtitle = ParagraphStyle("PdfSubtitle", fontName="ScheduleFont", fontSize=11, leading=14, alignment=1, textColor=colors.HexColor("#475569"), spaceAfter=2)
    story = []

    for index, (selected_day, range_selected_date) in enumerate(render_days):
        selected_date = range_selected_date or (schedule_date if day == selected_day and schedule_date else (
            year.start_date - timedelta(days=year.start_date.isoweekday() - 1) + timedelta(days=(week_number - 1) * 7 + selected_day - 1)
            if year else None
        ))
        date_line = f"ДАТА: {selected_date.strftime('%d.%m.%Y')}" if selected_date else ""
        story.extend([
            Paragraph("РАСПИСАНИЕ ЗАНЯТИЙ", title),
            Paragraph(date_line, subtitle) if date_line else Spacer(1, 1 * mm),
            Paragraph(f"{day_names[selected_day - 1]}  •  НЕДЕЛЯ {week_number}", subtitle),
            Spacer(1, 3 * mm),
        ])

        day_entries = [entry for entry in entries if entry.day_of_week == selected_day and (not range_selected_date or entry.schedule_date == selected_date)]
        day_curators = [item for item in curator_hours if item.day_of_week == selected_day]
        specific_slots = {
            (item.group_id, item.time_slot + offset)
            for item in day_curators
            if item.group_id not in (0, None)
            for offset in range(item.duration)
        }
        rows_by_group = {}

        for entry in day_entries:
            if not group_has_classes_on_date(db, entry.group_id, academic_year_id, selected_date):
                continue
            teacher_name = teachers.get(entry.teacher_id, "Не назначен")
            if entry.teacher2_id:
                teacher_name += f" / {teachers.get(entry.teacher2_id, '')}"
            rows_by_group.setdefault(entry.group_id, []).append((
                entry.time_slot,
                0,
                [str(group_numbers.get(entry.group_id, entry.group_id)), str(entry.time_slot), entry.subject_name or "-", " / ".join(entry_room_names(entry)) or "-", teacher_name],
                False,
            ))

        for item in day_curators:
            target_groups = [item.group_id] if item.group_id not in (0, None) else [group_id for group_id in group_numbers if (group_id, item.time_slot) not in specific_slots]
            target_groups = [group_id for group_id in target_groups if group_id in group_records]
            for group_id in target_groups:
                if not group_has_classes_on_date(db, group_id, academic_year_id, selected_date):
                    continue
                override = curator_overrides.get((group_id, item.id, selected_date)) if selected_date else None
                if override and override.is_hidden:
                    continue
                slot_label = str(item.time_slot) if item.duration == 1 else f"{item.time_slot}-{item.time_slot + item.duration - 1}"
                group = group_records.get(group_id)
                curator_teacher_id = override.teacher_id if override and override.teacher_id is not None else (item.teacher_id or getattr(group, "curator_teacher_id", None))
                curator_room = override.room_name if override and override.room_name is not None else (item.room_name or getattr(group, "curator_room_name", None))
                hour_name = "Информационный час" if item.hour_type == "information" else "Кураторский час"
                rows_by_group.setdefault(group_id, []).append((
                    item.time_slot,
                    1,
                    [str(group_numbers.get(group_id, group_id)), slot_label, hour_name, curator_room or "-", teachers.get(curator_teacher_id, "Куратор не указан")],
                    True,
                ))

        rows = [["№ группы", "№ урока", "Предмет", "Кабинет", "Преподаватель"]]
        group_spans = []
        curator_rows = []
        ordered_groups = sorted(rows_by_group, key=lambda group_id: (int(group_numbers.get(group_id, group_id)), int(group_id)))
        for group_index, group_id in enumerate(ordered_groups):
            group_rows = sorted(rows_by_group[group_id], key=lambda item: (item[0], item[1]))
            group_start = len(rows)
            for row_index, (slot, kind, row, is_curator) in enumerate(group_rows):
                # Одна объединённая ячейка на весь блок группы вместо повторения номера.
                row[0] = str(group_numbers.get(group_id, group_id)) if row_index == 0 else ""
                rows.append(row)
                if is_curator:
                    curator_rows.append(len(rows) - 1)
            group_spans.append((group_start, len(rows) - 1))

        subject_width = max([stringWidth(str(entry.subject_name or "Предмет"), "ScheduleFont", 8) + 10 * mm for entry in day_entries] or [45 * mm])
        subject_width = min(max(subject_width, 45 * mm), 125 * mm)
        room_width = max([stringWidth(str(row[3]), "ScheduleFont", 8) + 10 * mm for row in rows[1:]] or [27 * mm])
        room_width = min(max(room_width, 27 * mm), 45 * mm)
        for row in rows[1:]:
            row[2] = fit_pdf_cell(row[2], subject_width - 14)
            row[3] = fit_pdf_cell(row[3], room_width - 14)
        table = Table(rows, colWidths=[23 * mm, 20 * mm, subject_width, room_width, 52 * mm], repeatRows=1, hAlign="CENTER")
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, -1), "ScheduleFont"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        for group_index, (start_row, end_row) in enumerate(group_spans):
            style.append(("SPAN", (0, start_row), (0, end_row)))
            if group_index:
                style.append(("LINEABOVE", (0, start_row), (-1, start_row), 0.35, colors.black))
            style.append(("FONTNAME", (0, start_row), (0, start_row), "ScheduleFont-Bold"))
            style.append(("FONTSIZE", (0, start_row), (0, start_row), 10))
            style.append(("BACKGROUND", (0, start_row), (0, end_row), colors.HexColor("#e8f3f1") if group_index % 2 == 0 else colors.HexColor("#eef2f7")))
            style.append(("TEXTCOLOR", (0, start_row), (0, start_row), colors.HexColor("#0f766e")))
        for row in curator_rows:
            # Не перекрываем цельный фон объединённой ячейки группы.
            style.append(("BACKGROUND", (1, row), (-1, row), colors.HexColor("#fff7ed")))
            style.append(("TEXTCOLOR", (2, row), (2, row), colors.HexColor("#b45309")))
        table.setStyle(TableStyle(style))
        story.append(table)
        if index < len(render_days) - 1:
            story.append(PageBreak())

    document.build(story)
    buffer.seek(0)
    return buffer


def build_teachers_schedule_pdf(db: Session, week_number: int, day: Optional[int] = None, schedule_date: Optional[date] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None):
    PdfService.register_schedule_fonts()
    group_records = {group.id: group for group in db.query(models.Group).all()}
    groups = {group_id: group.number for group_id, group in group_records.items()}
    teachers = {teacher.id: teacher.name for teacher in db.query(models.Teacher).all()}
    year = db.query(models.AcademicYear).filter_by(id=academic_year_id).first() if academic_year_id else db.query(models.AcademicYear).filter_by(is_active=True).first()
    academic_year_id = year.id if year else academic_year_id
    curator_hours = db.query(models.CuratorHour).filter(models.CuratorHour.is_active.is_(True), common_curator_hour_filter()).all()
    curator_overrides = {
        (item.group_id, item.curator_hour_id, item.schedule_date): item
        for item in db.query(models.GroupCuratorHourOverride).all()
    }
    query = db.query(models.ScheduleEntry)
    if start_date and end_date:
        query = query.filter(models.ScheduleEntry.schedule_date >= start_date, models.ScheduleEntry.schedule_date <= end_date)
    else:
        query = query.filter(models.ScheduleEntry.week_number == week_number)
    if academic_year_id:
        query = query.filter(models.ScheduleEntry.academic_year_id == academic_year_id)
    if day is not None:
        query = query.filter(models.ScheduleEntry.day_of_week == day)
    entries = query.order_by(models.ScheduleEntry.day_of_week, models.ScheduleEntry.time_slot).all()
    available_days = {entry.day_of_week for entry in entries}
    available_days.update(item.day_of_week for item in curator_hours)
    if start_date and end_date:
        range_dates, cursor = [], start_date
        while cursor <= end_date:
            if cursor.isoweekday() <= 6: range_dates.append((cursor.isoweekday(), cursor))
            cursor += timedelta(days=1)
        render_days = range_dates
    else:
        render_days = [(item, None) for item in ([day] if day else sorted(available_days) or list(range(1, 6)))]
    day_names = ["ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ", "ПЯТНИЦА", "СУББОТА"]
    buffer = io.BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=8 * mm, rightMargin=8 * mm, topMargin=9 * mm, bottomMargin=9 * mm)
    title = ParagraphStyle("TeachersPdfTitle", fontName="ScheduleFont", fontSize=16, leading=19, alignment=1, textColor=colors.HexColor("#0f172a"), spaceAfter=2)
    subtitle = ParagraphStyle("TeachersPdfSubtitle", fontName="ScheduleFont", fontSize=11, leading=14, alignment=1, textColor=colors.HexColor("#475569"), spaceAfter=2)
    story = []

    for index, (selected_day, range_selected_date) in enumerate(render_days):
        selected_date = range_selected_date or (schedule_date if day == selected_day and schedule_date else (
            year.start_date - timedelta(days=year.start_date.isoweekday() - 1) + timedelta(days=(week_number - 1) * 7 + selected_day - 1)
            if year else None
        ))
        date_line = f"ДАТА: {selected_date.strftime('%d.%m.%Y')}" if selected_date else ""
        story.extend([
            Paragraph("РАСПИСАНИЕ ПРЕПОДАВАТЕЛЕЙ", title),
            Paragraph(date_line, subtitle) if date_line else Spacer(1, 1 * mm),
            Paragraph(f"{day_names[selected_day - 1]}  •  НЕДЕЛЯ {week_number}", subtitle),
            Spacer(1, 3 * mm),
        ])
        # Timetable grid: teachers form the rows, lesson numbers form the columns.
        # Paragraphs deliberately wrap full subject names instead of abbreviating them.
        rows_by_teacher = {}
        for entry in (entry for entry in entries if entry.day_of_week == selected_day and (not range_selected_date or entry.schedule_date == selected_date)):
            if not group_has_classes_on_date(db, entry.group_id, academic_year_id, selected_date):
                continue
            for teacher_id in {teacher_id for teacher_id in (entry.teacher_id, entry.teacher2_id) if teacher_id}:
                rows_by_teacher.setdefault(teacher_id, {})[entry.time_slot] = {
                    "subject": entry.subject_name or "—",
                    "group": groups.get(entry.group_id, entry.group_id),
                    "room": " / ".join(entry_room_names(entry)) or "—",
                    "curator": False,
                }
        for item in (item for item in curator_hours if item.day_of_week == selected_day):
            target_groups = [item.group_id] if item.group_id not in (0, None) else list(groups)
            for group_id in target_groups:
                if not group_has_classes_on_date(db, group_id, academic_year_id, selected_date):
                    continue
                override = curator_overrides.get((group_id, item.id, selected_date)) if selected_date else None
                if override and override.is_hidden:
                    continue
                group = group_records.get(group_id)
                curator_teacher_id = override.teacher_id if override and override.teacher_id is not None else (item.teacher_id or getattr(group, "curator_teacher_id", None))
                curator_room = override.room_name if override and override.room_name is not None else (item.room_name or getattr(group, "curator_room_name", None))
                if not curator_teacher_id:
                    continue
                group_label = f"гр. {groups.get(group_id, group_id)}"
                for slot in range(item.time_slot, item.time_slot + item.duration):
                    existing = rows_by_teacher.setdefault(curator_teacher_id, {}).get(slot)
                    if existing and existing.get("curator"):
                        existing["group"] = f"{existing['group']}, {group_label}"
                    else:
                        rows_by_teacher[curator_teacher_id][slot] = {
                            "subject": "Информационный час" if item.hour_type == "information" else "Кураторский час",
                            "group": group_label,
                            "room": curator_room or "—",
                            "curator": True,
                        }

        lesson_slots = list(range(1, max([entry.time_slot for entry in entries if entry.day_of_week == selected_day] + [item.time_slot + item.duration - 1 for item in curator_hours if item.day_of_week == selected_day] + [12]) + 1))
        rows = [["Преподаватель"] + [str(slot) for slot in lesson_slots]]
        ordered_teachers = sorted(rows_by_teacher, key=lambda teacher_id: teachers.get(teacher_id, "").casefold())
        cell_style = ParagraphStyle("TeachersGridCell", fontName="ScheduleFont", fontSize=6.4, leading=7.4, alignment=1, textColor=colors.HexColor("#0f172a"))
        for teacher_id in ordered_teachers:
            row = [Paragraph(teachers.get(teacher_id, f"Преподаватель {teacher_id}"), ParagraphStyle("TeacherName", parent=cell_style, fontName="ScheduleFont-Bold", fontSize=7.3, leading=8.5, textColor=colors.HexColor("#0f766e")))]
            for slot in lesson_slots:
                item = rows_by_teacher[teacher_id].get(slot)
                if not item:
                    row.append("")
                    continue
                label = f"{item['subject']}<br/><font size=5.7>Гр. {item['group']} · каб. {item['room']}</font>"
                row.append(Paragraph(label, cell_style))
            rows.append(row)

        page_width = landscape(A4)[0] - 16 * mm
        teacher_width = min(48 * mm, max(36 * mm, page_width * 0.18))
        slot_width = (page_width - teacher_width) / len(lesson_slots)
        table = Table(rows, colWidths=[teacher_width] + [slot_width] * len(lesson_slots), repeatRows=1, hAlign="CENTER")
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, -1), "ScheduleFont"),
            ("FONTSIZE", (0, 0), (-1, 0), 7),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
        for row_index in range(1, len(rows)):
            style.append(("BACKGROUND", (0, row_index), (0, row_index), colors.HexColor("#e8f3f1") if row_index % 2 else colors.HexColor("#eef2f7")))
        table.setStyle(TableStyle(style))
        story.append(table)
        if index < len(render_days) - 1:
            story.append(PageBreak())
    document.build(story)
    buffer.seek(0)
    return buffer


def build_hours_statement_pdf(db: Session, group_id: int, start_date: date, end_date: date):
    group = db.query(models.Group).filter_by(id=group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    if end_date < start_date:
        raise HTTPException(status_code=400, detail="Дата окончания раньше даты начала")

    font_path = next((path for path in ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/Library/Fonts/Arial Unicode.ttf"] if Path(path).exists()), None)
    if not font_path:
        raise HTTPException(status_code=500, detail="Не найден шрифт для PDF")
    pdfmetrics.registerFont(TTFont("StatementFont", font_path))
    bold_font_path = next((path for path in ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/Library/Fonts/Arial Bold.ttf"] if Path(path).exists()), font_path)
    pdfmetrics.registerFont(TTFont("StatementFont-Bold", bold_font_path))

    term_by_id = {term.id: term for term in db.query(models.GroupTerm).filter_by(group_id=group.id).all()}
    teachers = {teacher.id: teacher.name for teacher in db.query(models.Teacher).all()}
    plans = []
    for plan in db.query(models.CoursePlan).filter_by(group_id=group.id).all():
        term = term_by_id.get(plan.term_id)
        if term and (term.end_date < start_date or term.start_date > end_date):
            continue
        plans.append(plan)

    entries = db.query(models.ScheduleEntry).filter(
        models.ScheduleEntry.group_id == group.id,
        models.ScheduleEntry.schedule_date.isnot(None),
        models.ScheduleEntry.schedule_date >= start_date,
        models.ScheduleEntry.schedule_date <= end_date,
    ).order_by(models.ScheduleEntry.schedule_date, models.ScheduleEntry.time_slot).all()

    assignments = PlanAssignments(plans)
    rows_by_key = {}
    for plan in plans:
        key = ("plan", plan.id)
        rows_by_key[key] = {
            "subject": plan.subject_name or "Без названия",
            "teacher": " / ".join(filter(None, [teachers.get(plan.teacher_id), teachers.get(plan.teacher2_id)])) or "Не назначен",
            "plan": int(plan.total_hours or 0),
            "hours": {},
        }
    for entry in entries:
        plan = assignments.for_entry(entry)
        key = ("plan", plan.id) if plan else ("entry", plan_scope(entry), entry.teacher_id, entry.teacher2_id)
        if key not in rows_by_key:
            rows_by_key[key] = {
                "subject": entry.subject_name or "Без названия",
                "teacher": " / ".join(filter(None, [teachers.get(entry.teacher_id), teachers.get(entry.teacher2_id)])) or "Не назначен",
                "plan": 0,
                "hours": {},
            }
        rows_by_key[key]["hours"][entry.schedule_date] = rows_by_key[key]["hours"].get(entry.schedule_date, 0) + 1

    buffer = io.BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=8 * mm, rightMargin=8 * mm, topMargin=9 * mm, bottomMargin=9 * mm)
    title = ParagraphStyle("StatementTitle", fontName="StatementFont-Bold", fontSize=15, leading=18, alignment=1, textColor=colors.HexColor("#0f172a"), spaceAfter=2)
    subtitle = ParagraphStyle("StatementSubtitle", fontName="StatementFont", fontSize=9, leading=12, alignment=1, textColor=colors.HexColor("#475569"), spaceAfter=4)
    cell_subject = ParagraphStyle("StatementSubject", fontName="StatementFont-Bold", fontSize=6.3, leading=7.6, textColor=colors.HexColor("#0f172a"))
    cell_teacher = ParagraphStyle("StatementTeacher", fontName="StatementFont", fontSize=6.1, leading=7.4, textColor=colors.HexColor("#0f172a"))
    months_ru = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
    story = [
        Paragraph("ВЕДОМОСТЬ УЧЁТА ПРОВЕДЁННЫХ ЧАСОВ", title),
        Paragraph(f"Группа {group.number}  •  период: {start_date.strftime('%d.%m.%Y')} — {end_date.strftime('%d.%m.%Y')}", subtitle),
        Spacer(1, 3 * mm),
    ]

    month_start = date(start_date.year, start_date.month, 1)
    while month_start <= end_date:
        next_month = date(month_start.year + (month_start.month == 12), 1 if month_start.month == 12 else month_start.month + 1, 1)
        month_end = next_month - timedelta(days=1)
        visible_start, visible_end = max(start_date, month_start), min(end_date, month_end)
        days = [visible_start + timedelta(days=offset) for offset in range((visible_end - visible_start).days + 1)]
        story.append(Paragraph(f"{months_ru[month_start.month - 1]} {month_start.year}", ParagraphStyle("StatementMonth", parent=subtitle, fontName="StatementFont-Bold", fontSize=11, textColor=colors.HexColor("#0f766e"), spaceAfter=2)))
        header = ["№", "Предмет", "Преподаватель"] + [str(day.day) for day in days] + ["Итого", "План"]
        table_rows = [header]
        ordered_rows = sorted(rows_by_key.values(), key=lambda row: (row["subject"].casefold(), row["teacher"].casefold()))
        for index, row in enumerate(ordered_rows, 1):
            monthly_total = sum(row["hours"].get(day, 0) for day in days)
            table_rows.append([
                str(index),
                Paragraph(escape(row["subject"]), cell_subject),
                Paragraph(escape(row["teacher"]), cell_teacher),
            ] + [str(row["hours"].get(day, "")) for day in days] + [str(monthly_total) if monthly_total else "", str(row["plan"]) if row["plan"] else "—"])
        if not ordered_rows:
            table_rows.append(["", "Занятий за выбранный период нет", ""] + [""] * (len(days) + 2))
        fixed_width = 7 * mm + 46 * mm + 41 * mm + 10 * mm + 10 * mm
        page_width = landscape(A4)[0] - document.leftMargin - document.rightMargin
        day_width = max(4.3 * mm, (page_width - fixed_width) / max(1, len(days)))
        widths = [7 * mm, 46 * mm, 41 * mm] + [day_width] * len(days) + [10 * mm, 10 * mm]
        table = Table(table_rows, colWidths=widths, repeatRows=1)
        style = [
            ("FONTNAME", (0, 0), (-1, 0), "StatementFont-Bold"), ("FONTSIZE", (0, 0), (-1, 0), 6.5),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 1), (-1, -1), "StatementFont"), ("FONTSIZE", (0, 1), (-1, -1), 6.3),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (0, 0), (0, -1), "CENTER"), ("ALIGN", (3, 0), (-1, -1), "CENTER"),
            ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
        for row_index in range(1, len(table_rows)):
            if row_index % 2 == 0:
                style.append(("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#f8fafc")))
        table.setStyle(TableStyle(style))
        story.append(table)
        if next_month <= end_date:
            story.append(PageBreak())
        month_start = next_month
    document.build(story)
    buffer.seek(0)
    return buffer


def build_teacher_hours_statement_pdf(db: Session, teacher_id: int, start_date: date, end_date: date):
    teacher = db.query(models.Teacher).filter_by(id=teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Преподаватель не найден")
    if end_date < start_date:
        raise HTTPException(status_code=400, detail="Дата окончания раньше даты начала")

    font_path = next((path for path in ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/Library/Fonts/Arial Unicode.ttf"] if Path(path).exists()), None)
    if not font_path:
        raise HTTPException(status_code=500, detail="Не найден шрифт для PDF")
    pdfmetrics.registerFont(TTFont("TeacherStatementFont", font_path))
    bold_font_path = next((path for path in ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/Library/Fonts/Arial Bold.ttf"] if Path(path).exists()), font_path)
    pdfmetrics.registerFont(TTFont("TeacherStatementFont-Bold", bold_font_path))

    groups = {group.id: group for group in db.query(models.Group).all()}
    plans = db.query(models.CoursePlan).filter(
        (models.CoursePlan.teacher_id == teacher_id) | (models.CoursePlan.teacher2_id == teacher_id)
    ).all()
    plan_by_group = {}
    for plan in plans:
        plan_by_group[plan.group_id] = plan_by_group.get(plan.group_id, 0) + int(plan.total_hours or 0)
    entries = db.query(models.ScheduleEntry).filter(
        (models.ScheduleEntry.teacher_id == teacher_id) | (models.ScheduleEntry.teacher2_id == teacher_id),
        models.ScheduleEntry.schedule_date.isnot(None),
        models.ScheduleEntry.schedule_date >= start_date,
        models.ScheduleEntry.schedule_date <= end_date,
    ).order_by(models.ScheduleEntry.schedule_date, models.ScheduleEntry.time_slot).all()
    actual = {}
    for entry in entries:
        actual[(entry.group_id, entry.schedule_date)] = actual.get((entry.group_id, entry.schedule_date), 0) + 1
    group_ids = sorted(set(plan_by_group) | {entry.group_id for entry in entries}, key=lambda group_id: int(groups.get(group_id).number if groups.get(group_id) else group_id))
    if not group_ids:
        group_ids = []

    buffer = io.BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=8 * mm, rightMargin=8 * mm, topMargin=9 * mm, bottomMargin=9 * mm)
    title = ParagraphStyle("TeacherStatementTitle", fontName="TeacherStatementFont-Bold", fontSize=15, leading=18, alignment=1, textColor=colors.HexColor("#0f172a"), spaceAfter=2)
    subtitle = ParagraphStyle("TeacherStatementSubtitle", fontName="TeacherStatementFont", fontSize=9, leading=12, alignment=1, textColor=colors.HexColor("#475569"), spaceAfter=4)
    month_cell = ParagraphStyle("TeacherStatementMonthCell", fontName="TeacherStatementFont-Bold", fontSize=7, leading=8, alignment=0, textColor=colors.HexColor("#0f172a"))
    months_ru = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
    story = [
        Paragraph("УЧЁТ ЧАСОВ УЧЕБНОЙ РАБОТЫ", title),
        Paragraph(f"Преподаватель: {escape(teacher.name)}  •  период: {start_date.strftime('%d.%m.%Y')} — {end_date.strftime('%d.%m.%Y')}", subtitle),
        Spacer(1, 3 * mm),
    ]
    page_width = landscape(A4)[0] - document.leftMargin - document.rightMargin
    months = []
    month_start = date(start_date.year, start_date.month, 1)
    while month_start <= end_date:
        next_month = date(month_start.year + (month_start.month == 12), 1 if month_start.month == 12 else month_start.month + 1, 1)
        visible_start, visible_end = max(start_date, month_start), min(end_date, next_month - timedelta(days=1))
        days = [visible_start + timedelta(days=offset) for offset in range((visible_end - visible_start).days + 1)]
        months.append((months_ru[month_start.month - 1], month_start.year, days))
        month_start = next_month
    groups_per_page = 12
    chunks = [group_ids[index:index + groups_per_page] for index in range(0, len(group_ids), groups_per_page)] or [[]]
    for chunk_index, chunk in enumerate(chunks):
        if chunk_index:
            story.append(PageBreak())
        header = ["Месяц"] + [str(groups[group_id].number) for group_id in chunk] + ["Итого"]
        rows = [header]
        month_values = []
        for month_name, year, days in months:
            values = [sum(actual.get((group_id, day), 0) for day in days) or "" for group_id in chunk]
            month_total = sum(value for value in values if isinstance(value, int))
            month_values.append((values, month_total))
            rows.append([Paragraph(escape(month_name), month_cell)] + values + [month_total or ""])
        total_values = [sum(value for values, _ in month_values for value in [values[index]] if isinstance(value, int)) or "" for index in range(len(chunk))]
        total_actual = sum(value for value in total_values if isinstance(value, int))
        plan_values = [plan_by_group.get(group_id, 0) or "" for group_id in chunk]
        plan_total = sum(plan_by_group.get(group_id, 0) for group_id in chunk)
        rows.extend([
            ["Всего"] + total_values + [total_actual or ""],
            ["По плану"] + plan_values + [plan_total or ""],
            ["Не выполнено"] + [max(0, (plan_by_group.get(group_id, 0) - (total_values[index] or 0))) or "" for index, group_id in enumerate(chunk)] + [max(0, plan_total - total_actual) or ""],
            ["Сверх плана"] + [max(0, ((total_values[index] or 0) - plan_by_group.get(group_id, 0))) or "" for index, group_id in enumerate(chunk)] + [max(0, total_actual - plan_total) or ""],
        ])
        first_width = 23 * mm
        group_width = (page_width - first_width) / max(1, len(chunk) + 1)
        table = Table(rows, colWidths=[first_width] + [group_width] * (len(chunk) + 1), repeatRows=1)
        style = [
            ("FONTNAME", (0, 0), (-1, 0), "TeacherStatementFont-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 7),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")), ("ALIGN", (1, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("FONTNAME", (0, len(rows) - 4), (-1, -1), "TeacherStatementFont-Bold"), ("LINEABOVE", (0, len(rows) - 4), (-1, len(rows) - 4), 0.8, colors.HexColor("#0f172a")),
        ]
        for row_index in range(1, len(rows)):
            if row_index % 2 == 0:
                style.append(("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#f8fafc")))
        table.setStyle(TableStyle(style))
        story.append(table)
    document.build(story)
    buffer.seek(0)
    return buffer


@app.get("/export/hours-statement.pdf")
def export_hours_statement_pdf(group_id: int, start_date: date, end_date: date, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    filename = f"vedomost_group_{group_id}_{start_date.isoformat()}_{end_date.isoformat()}.pdf"
    return StreamingResponse(build_hours_statement_pdf(db, group_id, start_date, end_date), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/export/teacher-hours-statement.pdf")
def export_teacher_hours_statement_pdf(teacher_id: int, start_date: date, end_date: date, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    filename = f"vedomost_teacher_{teacher_id}_{start_date.isoformat()}_{end_date.isoformat()}.pdf"
    return StreamingResponse(build_teacher_hours_statement_pdf(db, teacher_id, start_date, end_date), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def resolved_export_schedule_date(db: Session, week_number: int, day: Optional[int], academic_year_id: Optional[int], fallback: Optional[date]) -> Optional[date]:
    if day is None:
        return fallback
    year = db.query(models.AcademicYear).filter_by(id=academic_year_id).first() if academic_year_id else db.query(models.AcademicYear).filter_by(is_active=True).first()
    if not year:
        return fallback
    first_monday = year.start_date - timedelta(days=year.start_date.isoweekday() - 1)
    return first_monday + timedelta(days=(week_number - 1) * 7 + day - 1)


@app.get("/export/schedule.pdf")
def export_schedule_pdf(week_number: int = 1, day: Optional[int] = None, schedule_date: Optional[date] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    if not (start_date and end_date): schedule_date = resolved_export_schedule_date(db, week_number, day, academic_year_id, schedule_date)
    filename = f"schedule_{start_date.isoformat()}_{end_date.isoformat()}" if start_date and end_date else f"schedule_week_{week_number}_{schedule_date.isoformat() if schedule_date else ''}" + (f"_day_{day}" if day else "")
    return StreamingResponse(build_schedule_pdf(db, week_number, day, schedule_date, academic_year_id, start_date, end_date), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'})


@app.get("/export/teachers.pdf")
def export_teachers_schedule_pdf(week_number: int = 1, day: Optional[int] = None, schedule_date: Optional[date] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    if not (start_date and end_date): schedule_date = resolved_export_schedule_date(db, week_number, day, academic_year_id, schedule_date)
    filename = f"teachers_schedule_{start_date.isoformat()}_{end_date.isoformat()}" if start_date and end_date else f"teachers_schedule_week_{week_number}_{schedule_date.isoformat() if schedule_date else ''}" + (f"_day_{day}" if day else "")
    return StreamingResponse(build_teachers_schedule_pdf(db, week_number, day, schedule_date, academic_year_id, start_date, end_date), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'})


def teacher_works_on_day(teacher, day_of_week: int) -> bool:
    try:
        working_days = {int(value.strip()) for value in (teacher.working_days or "1,2,3,4,5").split(",")}
    except (AttributeError, TypeError, ValueError):
        working_days = {1, 2, 3, 4, 5}
    return day_of_week in working_days and teacher.is_active and not teacher.on_vacation and not teacher.is_sick


def teacher_is_on_vacation(teacher, week_number: int) -> bool:
    try:
        vacation_weeks = {int(value.strip()) for value in (teacher.vacation_weeks or "").split(",") if value.strip()}
    except (AttributeError, TypeError, ValueError):
        vacation_weeks = set()
    return week_number in vacation_weeks


def entry_calendar_date(data: schemas.ScheduleEntryBase, db: Session) -> Optional[date]:
    year = db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first() if data.academic_year_id else None
    if not year:
        if data.schedule_date:
            raise HTTPException(status_code=400, detail="Для проверки даты занятия укажите учебный год")
        return None
    monday = year.start_date - timedelta(days=year.start_date.isoweekday() - 1)
    expected = monday + timedelta(days=(data.week_number - 1) * 7 + data.day_of_week - 1)
    if data.schedule_date and data.schedule_date != expected:
        raise HTTPException(status_code=400, detail="Дата занятия не соответствует выбранной неделе и дню")
    return expected


def is_teacher_on_date_vacation(teacher_id: int, academic_year_id: Optional[int], target_date: Optional[date], db: Session) -> bool:
    if not target_date or not academic_year_id:
        return False
    return db.query(models.TeacherVacation).filter(
        models.TeacherVacation.teacher_id == teacher_id,
        models.TeacherVacation.academic_year_id == academic_year_id,
        models.TeacherVacation.start_date <= target_date,
        models.TeacherVacation.end_date >= target_date,
    ).first() is not None


def validate_schedule_entry(data: schemas.ScheduleEntryCreate, db: Session, exclude_entry_id: Optional[int] = None):
    term = None
    if data.term_id is not None:
        term = db.query(models.GroupTerm).filter_by(id=data.term_id, group_id=data.group_id).first()
        if term is None:
            raise HTTPException(status_code=400, detail="Выбранный семестр не принадлежит этой группе")
        if data.academic_year_id not in (None, term.academic_year_id):
            raise HTTPException(status_code=400, detail="Выбранный семестр относится к другому учебному году")
        data.academic_year_id = term.academic_year_id

    ensure_week_editable(data.group_id, data.week_number, data.academic_year_id, db)
    target_date = entry_calendar_date(data, db)
    data.schedule_date = target_date
    if term and target_date:
        if target_date < term.start_date or target_date > term.end_date:
            raise HTTPException(status_code=409, detail="Дата занятия находится за пределами выбранного семестра")
        if term.weekly_hours_limit is not None:
            lessons = db.query(models.ScheduleEntry).filter_by(
                term_id=term.id, group_id=term.group_id, week_number=data.week_number,
            )
            if exclude_entry_id is not None:
                lessons = lessons.filter(models.ScheduleEntry.id != exclude_entry_id)
            if lessons.count() >= term.weekly_hours_limit:
                raise HTTPException(status_code=409, detail=f"У группы уже есть {term.weekly_hours_limit} учебных часов на этой неделе")
    if target_date and target_date.isoweekday() == 7:
        raise HTTPException(status_code=409, detail="В воскресенье занятия не проводятся")
    if target_date and data.academic_year_id and db.query(models.AcademicDayOff).filter_by(academic_year_id=data.academic_year_id, day_date=target_date).first():
        raise HTTPException(status_code=409, detail="Эта дата объявлена общим выходным")
    if target_date and data.academic_year_id and db.query(models.GroupBreakDay).filter_by(
        academic_year_id=data.academic_year_id, group_id=data.group_id, day_date=target_date
    ).first():
        raise HTTPException(status_code=409, detail="Для этой группы установлен перерыв на выбранную дату")
    teacher_ids = {teacher_id for teacher_id in (data.teacher_id, data.teacher2_id) if teacher_id}
    requested_rooms = {name for name in entry_room_names(data) if name != "Без кабинета"}
    if data.room2_name and data.room_name.strip() == data.room2_name.strip():
        raise HTTPException(status_code=400, detail="Выберите разные кабинеты для занятия")
    selected_teachers = db.query(models.Teacher).filter(models.Teacher.id.in_(teacher_ids)).all()
    if len(selected_teachers) != len(teacher_ids):
        raise HTTPException(status_code=400, detail="Выбранный преподаватель не найден")
    for teacher in selected_teachers:
        if not teacher_works_on_day(teacher, data.day_of_week):
            raise HTTPException(status_code=409, detail=f"Преподаватель {teacher.name} не работает в выбранный день")
        if teacher_is_on_vacation(teacher, data.week_number):
            raise HTTPException(status_code=409, detail=f"Преподаватель {teacher.name} находится в отпуске на этой неделе")
        if is_teacher_on_date_vacation(teacher.id, data.academic_year_id, target_date, db):
            raise HTTPException(status_code=409, detail=f"Преподаватель {teacher.name} находится в отпуске в эту дату")
    blocked_hours = db.query(models.CuratorHour).filter(
        or_(common_curator_hour_filter(), models.CuratorHour.group_id == data.group_id),
        models.CuratorHour.day_of_week == data.day_of_week,
        models.CuratorHour.is_active.is_(True),
        models.CuratorHour.time_slot <= data.time_slot,
        models.CuratorHour.time_slot + models.CuratorHour.duration > data.time_slot,
    ).all()
    hidden_hour_ids = {
        item.curator_hour_id for item in db.query(models.GroupCuratorHourOverride).filter_by(
            group_id=data.group_id, schedule_date=target_date, is_hidden=True
        ).all()
    }
    blocked = next((item for item in blocked_hours if item.id not in hidden_hour_ids), None)
    if blocked:
        raise HTTPException(status_code=409, detail="Этот слот заблокирован кураторским часом")
    group = db.query(models.Group).filter_by(id=data.group_id).first()
    if group and data.day_of_week == 6 and not group.has_saturday:
        raise HTTPException(status_code=409, detail="Для этой группы суббота не включена")
    same_time_curators = db.query(models.CuratorHour).filter(
        models.CuratorHour.is_active.is_(True),
        models.CuratorHour.day_of_week == data.day_of_week,
        models.CuratorHour.time_slot <= data.time_slot,
        models.CuratorHour.time_slot + models.CuratorHour.duration > data.time_slot,
    ).all()
    curator_overrides = {
        (item.group_id, item.curator_hour_id): item
        for item in db.query(models.GroupCuratorHourOverride).filter_by(schedule_date=target_date).all()
    }
    curator_room_occupancy = {}
    for hour in same_time_curators:
        target_groups = db.query(models.Group).all() if not hour.group_id else db.query(models.Group).filter_by(id=hour.group_id).all()
        for curator_group in target_groups:
            if not group_has_classes_on_date(db, curator_group.id, data.academic_year_id, target_date):
                continue
            override = curator_overrides.get((curator_group.id, hour.id))
            if override and override.is_hidden:
                continue
            curator_teacher = override.teacher_id if override and override.teacher_id is not None else (hour.teacher_id or curator_group.curator_teacher_id)
            curator_room = override.room_name if override and override.room_name is not None else (hour.room_name or curator_group.curator_room_name)
            if curator_teacher in teacher_ids:
                raise HTTPException(status_code=409, detail="Преподаватель занят кураторским часом")
            if curator_room and curator_room.strip() != "Без кабинета":
                room_name = curator_room.strip()
                curator_room_occupancy[room_name] = curator_room_occupancy.get(room_name, 0) + 1
    query = db.query(models.ScheduleEntry).filter(
        models.ScheduleEntry.academic_year_id == data.academic_year_id,
        models.ScheduleEntry.week_number == data.week_number,
        models.ScheduleEntry.day_of_week == data.day_of_week,
        models.ScheduleEntry.time_slot == data.time_slot,
    )
    if exclude_entry_id:
        query = query.filter(models.ScheduleEntry.id != exclude_entry_id)
    entries = query.all()
    if any(entry.group_id == data.group_id for entry in entries):
        raise HTTPException(status_code=409, detail="У группы уже есть занятие в этот день и этот урок")
    teacher_subjects = slot_teacher_subjects(entries)
    busy_teachers = teacher_ids & teacher_subjects.keys()
    if busy_teachers:
        plan = db.query(models.CoursePlan).filter_by(
            id=data.overlap_plan_id, group_id=data.group_id, term_id=data.term_id, subject_name=data.subject_name,
        ).first() if data.overlap_plan_id else None
        if (not plan or not busy_teachers <= {plan.teacher_id, plan.teacher2_id}
                or any(teacher_subjects[teacher_id] != {data.subject_name} for teacher_id in busy_teachers)):
            raise HTTPException(status_code=409, detail="Преподаватель уже занят в этот день и этот урок")
    for room_name in requested_rooms:
        occupied = [entry for entry in entries if room_name in entry_room_names(entry)]
        room = db.query(models.Room).filter_by(name=room_name).first()
        capacity = max(1, int(room.max_simultaneous_groups or 1)) if room else 1
        if len(occupied) + curator_room_occupancy.get(room_name, 0) >= capacity:
            raise HTTPException(
                status_code=409,
                detail=f"Кабинет {room_name} уже достиг лимита: {capacity} групп(ы) одновременно",
            )


def assign_schedule_entry_plan(data: schemas.ScheduleEntryCreate, db: Session):
    plans = db.query(models.CoursePlan).filter_by(
        group_id=data.group_id, term_id=data.term_id, subject_name=data.subject_name,
    ).all()
    assignments = PlanAssignments(plans)
    if data.plan_id is None and data.overlap_plan_id is not None:
        # Older clients supply the selected plan only when confirming overlap.
        data.plan_id = next(
            (plan.id for plan in plans if plan.id == data.overlap_plan_id and plan_scope(plan) == plan_scope(data)),
            None,
        )
    plan = assignments.for_entry(data)
    if data.plan_id is not None and plan is None:
        raise HTTPException(status_code=400, detail="Учебный план не соответствует группе, предмету или периоду занятия")
    if plan is None and len(assignments.by_scope.get(plan_scope(data), ())) > 1:
        raise HTTPException(status_code=400, detail="Выберите учебный план для занятия")
    data.plan_id = plan.id if plan is not None else None


@app.post("/schedule/", response_model=schemas.ScheduleEntryOut)
def create_schedule_entry(entry_data: schemas.ScheduleEntryCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    validate_schedule_entry(entry_data, db)
    assign_schedule_entry_plan(entry_data, db)
    new_entry = models.ScheduleEntry(**entry_data.model_dump())
    db.add(new_entry)
    db.commit()
    db.refresh(new_entry)
    return new_entry

@app.put("/schedule/{entry_id}", response_model=schemas.ScheduleEntryOut)
def update_schedule_entry(entry_id: int, update_data: schemas.ScheduleEntryUpdate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    entry = db.query(models.ScheduleEntry).filter_by(id=entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Занятие не найдено")
    ensure_week_editable(entry.group_id, entry.week_number, entry.academic_year_id, db)
    validate_schedule_entry(update_data, db, exclude_entry_id=entry_id)
    if "plan_id" not in update_data.model_fields_set and plan_scope(entry) == plan_scope(update_data):
        update_data.plan_id = entry.plan_id
    assign_schedule_entry_plan(update_data, db)
    for key, value in update_data.model_dump().items(): setattr(entry, key, value)
    entry.is_generated = False
    db.commit()
    db.refresh(entry)
    return entry

@app.delete("/schedule/{entry_id}")
def delete_schedule_entry(entry_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    entry = db.query(models.ScheduleEntry).filter_by(id=entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Занятие не найдено")
    ensure_week_editable(entry.group_id, entry.week_number, entry.academic_year_id, db)
    db.delete(entry)
    db.commit()
    return {"ok": True}

app.include_router(create_publication_router(
    build_schedule_pdf=build_schedule_pdf,
    build_teachers_schedule_pdf=build_teachers_schedule_pdf,
    publish_student_package=publish_student_package_to_telegram,
    publish_pdf=publish_pdf_to_telegram,
    resolved_export_schedule_date=resolved_export_schedule_date,
    write_audit=write_audit,
))

# Frontend is served by the same process, so Docker needs only one service.
frontend_dir = Path(__file__).resolve().parents[2] / "frontend"
app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")
