"""HTTP routes for publishing generated schedules to Telegram."""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Annotated, Callable, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .. import database, models
from ..contracts import PublicationPeriod
from ..security import require_user
from ..services.publication_service import PublicationNotSent
from ..services.year_catalog import year_resource_ids


logger = logging.getLogger(__name__)
PUBLICATION_PATH = "/telegram/broadcast-schedule"
UNCONFIRMED = (
    "Приём расписания ещё не подтверждён сайтом. Проверьте рассылку в Telegram. "
    "Повтор этой операции не отправит второй экземпляр."
)


def replay_publication(record: models.TelegramPublicationRequest, scope: str) -> dict:
    if record.scope != scope:
        raise HTTPException(status_code=409, detail="Ключ уже использован для другой публикации")
    if record.result is None:
        raise HTTPException(status_code=409, detail=UNCONFIRMED)
    return record.result


def create_publication_router(*, build_schedule_pdf: Callable, build_teachers_schedule_pdf: Callable,
                              publish_student_package: Callable, publish_pdf: Callable,
                              resolved_export_schedule_date: Callable, write_audit: Callable) -> APIRouter:
    router = APIRouter()

    @router.post(PUBLICATION_PATH)
    def broadcast_schedule_to_telegram(
        request_key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[0-9a-f]{32}$")],
        week_number: int = 1,
        day: Optional[int] = None,
        schedule_date: Optional[date] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        academic_year_id: Optional[int] = None,
        audience: str = "student",
        current: models.User = Depends(require_user),
        db: Session = Depends(database.get_db),
    ):
        if audience not in {"student", "teacher"}:
            raise HTTPException(status_code=400, detail="Выберите студентов или преподавателей")
        user_id = current.id
        key = (user_id, request_key)
        scope = json.dumps([audience, academic_year_id, week_number, day, schedule_date, start_date, end_date], default=str)
        receipt = db.get(models.TelegramPublicationRequest, key)
        if receipt is not None:
            return replay_publication(receipt, scope)

        year = (
            db.get(models.AcademicYear, academic_year_id) if academic_year_id is not None
            else db.query(models.AcademicYear).filter_by(is_active=True).first()
        )
        if year is None:
            raise HTTPException(
                status_code=404 if academic_year_id is not None else 409,
                detail="Учебный год не найден" if academic_year_id is not None else "Учебный год не активирован",
            )
        year_id = year.id
        if not (start_date and end_date):
            schedule_date = resolved_export_schedule_date(db, week_number, day, year_id, schedule_date)
        first_monday = year.start_date - timedelta(days=year.start_date.isoweekday() - 1)
        week_start = first_monday + timedelta(days=(week_number - 1) * 7)
        filename = "Расписание.pdf" if audience == "student" else "Расписание преподавателей.pdf"
        if start_date and end_date:
            caption = f"Расписание на период: {start_date.strftime('%d.%m.%Y')} - {end_date.strftime('%d.%m.%Y')}"
        elif day and schedule_date:
            caption = f"Расписание на {schedule_date.strftime('%d.%m.%Y')}"
        else:
            caption = f"Расписание на неделю: {week_start.strftime('%d.%m.%Y')} - {(week_start + timedelta(days=5)).strftime('%d.%m.%Y')}"
        pdf = build_schedule_pdf(db, week_number, day, schedule_date, year_id, start_date, end_date) if audience == "student" else build_teachers_schedule_pdf(db, week_number, day, schedule_date, year_id, start_date, end_date)
        if audience == "student":
            group = models.Group
            groups = db.query(group).filter(
                group.id.in_(year_resource_ids("groups", year_id, include_archives=False)),
            ).order_by(group.number).all()
            group_pdfs = {
                group.number: build_schedule_pdf(db, week_number, day, schedule_date, year_id, start_date, end_date, group.number)
                for group in groups
            }
            period = PublicationPeriod(start_date=start_date, end_date=end_date, week_number=week_number, day_of_week=day)

        # Reserve the operation durably before starting the external side effect.
        claim = db.execute(insert(models.TelegramPublicationRequest).values(
            user_id=user_id, request_key=request_key, scope=scope,
        ).on_conflict_do_nothing())
        db.commit()
        if claim.rowcount == 0:
            receipt = db.get(models.TelegramPublicationRequest, key)
            if receipt is None:
                # The competing request could not connect and released its claim.
                raise HTTPException(status_code=409, detail="Повторите запрос публикации")
            return replay_publication(receipt, scope)

        try:
            if audience == "student":
                result = publish_student_package(
                    pdf, group_pdfs, filename, caption, academic_year_id=year_id, period=period,
                )
                entity_type, entity_id = "publication", result["publication_id"]
            else:
                result = publish_pdf(pdf, audience, filename, caption)
                entity_type, entity_id = "broadcast", str(result.get("job_id", ""))
            if not isinstance(result, dict) or not result:
                raise ValueError("Empty or invalid Telegram publication response")
        except PublicationNotSent:
            db.delete(db.get(models.TelegramPublicationRequest, key))
            db.commit()
            raise
        except Exception as exc:
            logger.exception("Could not confirm Telegram publication")
            raise HTTPException(status_code=503, detail=UNCONFIRMED) from exc

        # The bot accepted the request. Report that result even if the local
        # receipt or audit cannot be saved. The claim still prevents re-sending.
        try:
            with database.SessionLocal() as receipt_db:
                receipt_db.get(models.TelegramPublicationRequest, key).result = result
                receipt_db.commit()
        except Exception:
            logger.exception("Could not save Telegram publication receipt")
        try:
            with database.SessionLocal() as audit_db:
                write_audit(audit_db, user_id, "publish_schedule", "POST", PUBLICATION_PATH, 200, entity_type, entity_id, caption)
                audit_db.commit()
        except Exception:
            logger.exception("Could not audit Telegram publication")
        return result

    return router
