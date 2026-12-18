"""Compose the ASGI application, middleware, routes, and frontend."""

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .api import (
    academic_calendar,
    archives,
    auth,
    course_plans,
    curator_hours,
    exports,
    generation,
    groups,
    rooms,
    rules,
    schedule,
    system,
    teachers,
)
from .api.publication import create_publication_router
from .middleware import browser_security_headers, protect_site
from .migrations import require_current
from .security import configure as configure_security
from .services.audit import write_audit
from .services.publication_service import publish_pdf, publish_student_package
from .services.schedule_pdf import build_schedule_pdf, build_teachers_schedule_pdf
from .startup import application_lifespan, bootstrap_admin, load_env_file, validate_security_configuration


load_env_file()
validate_security_configuration()
configure_security(os.getenv("SESSION_SECRET", "change-this-session-secret"))
require_current()
bootstrap_admin()

app = FastAPI(title="Schedule System API", lifespan=application_lifespan)
app.middleware("http")(protect_site)
app.middleware("http")(browser_security_headers)

for module in (
    system,
    auth,
    rules,
    rooms,
    teachers,
    academic_calendar,
    groups,
    course_plans,
    curator_hours,
    archives,
    generation,
    schedule,
    exports,
):
    app.include_router(module.router)

app.include_router(create_publication_router(
    build_schedule_pdf=build_schedule_pdf,
    build_teachers_schedule_pdf=build_teachers_schedule_pdf,
    publish_student_package=publish_student_package,
    publish_pdf=publish_pdf,
    resolved_export_schedule_date=exports.resolved_export_schedule_date,
    write_audit=write_audit,
))

frontend_dir = Path(__file__).resolve().parents[2] / "frontend"
app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")
