"""Application configuration, database checks, and startup lifecycle."""

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from . import database, models
from .container_start import is_bootstrap_password_configured
from .security import hash_password, OWNER_ROLE
from .services.database_backup import backup_lifespan
from .services.generation_jobs import acquire_generation_lock, interrupt_unfinished_generation_jobs

logger = logging.getLogger(__name__)

def load_env_file():
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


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


@asynccontextmanager
async def application_lifespan(app: FastAPI):
    try:
        with database.SessionLocal() as db:
            lock = acquire_generation_lock(db)
            if lock is not None:
                with lock:
                    interrupted = interrupt_unfinished_generation_jobs(db)
                    db.commit()
                    if interrupted:
                        logger.warning("event=generation_jobs_interrupted count=%s", interrupted)
    except Exception:
        logger.exception("event=application_start_failed phase=generation_recovery")
        raise
    async with backup_lifespan(app):
        logger.info("event=application_started")
        yield


def create_initial_owner(db, login: str, password: str) -> None:
    login = login.strip()
    if not login or len(login) > 256:
        raise RuntimeError("Укажите ADMIN_LOGIN длиной от 1 до 256 символов.")
    if not is_bootstrap_password_configured(password) or len(password) > 1024:
        raise RuntimeError("Для создания первого владельца задайте собственный ADMIN_PASSWORD (до 1024 символов).")
    db.add(models.User(
        login=login,
        password_hash=hash_password(password),
        role=OWNER_ROLE,
        is_admin=True,
    ))
    db.commit()


def bootstrap_admin():
    with database.SessionLocal() as db:
        if db.query(models.User).count() == 0:
            create_initial_owner(db, os.getenv("ADMIN_LOGIN", "admin"), os.getenv("ADMIN_PASSWORD", ""))
