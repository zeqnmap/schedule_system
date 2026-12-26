"""Compose the ASGI application, middleware, routes, and frontend."""

import logging
import os
from pathlib import Path

from .log_config import configure_logging

logger = logging.getLogger(__name__)

try:
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from starlette.exceptions import HTTPException

    from .api import (
        academic_calendar,
        archives,
        auth,
        catalog_import,
        course_plans,
        curator_hours,
        exports,
        generation,
        groups,
        license,
        rooms,
        rules,
        schedule,
        system,
        teachers,
        year_catalog,
    )
    from .api.publication import create_publication_router
    from .licensing import store_from_environment
    from .middleware import browser_security_headers, log_http_error, log_server_error, protect_site
    from .migrations import require_current
    from .security import configure as configure_security
    from .services.audit import write_audit
    from .services.publication_service import publish_pdf, publish_student_package
    from .services.schedule_pdf import build_schedule_pdf, build_teachers_schedule_pdf
    from .startup import application_lifespan, bootstrap_admin, load_env_file, validate_security_configuration

    load_env_file()
except Exception:
    configure_logging()
    logger.exception("event=application_start_failed phase=load_application")
    raise

configure_logging()
phase = "security_configuration"
try:
    validate_security_configuration()
    configure_security(os.getenv("SESSION_SECRET", "change-this-session-secret"))
    phase = "database_schema"
    require_current()
    phase = "bootstrap_admin"
    bootstrap_admin()
except Exception:
    logger.exception("event=application_start_failed phase=%s", phase)
    raise

app = FastAPI(title="Schedule System API", lifespan=application_lifespan)
app.state.license_store = store_from_environment()
app.add_exception_handler(HTTPException, log_http_error)
app.add_exception_handler(Exception, log_server_error)
app.middleware("http")(protect_site)
app.middleware("http")(browser_security_headers)

for module in (
    system,
    auth,
    license,
    catalog_import,
    rules,
    rooms,
    teachers,
    academic_calendar,
    year_catalog,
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
