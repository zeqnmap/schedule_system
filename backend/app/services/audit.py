"""Audit records and best-effort recording of HTTP requests."""

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .. import database, models

logger = logging.getLogger(__name__)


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
