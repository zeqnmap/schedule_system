"""Preflight, generation endpoints, progress, and cancellation."""

import json
import logging
import queue
import threading
from datetime import date
from time import monotonic
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from .. import database, models, schemas, solver
from ..security import is_owner, require_admin
from ..services.audit import record_request_audit, utc_now
from ..services.generation_jobs import (
    acquire_generation_lock,
    create_generation_job,
    finish_generation_job,
    generation_controls,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def log_generation_result(job_id: int, status: str, started: float, progress: list[int],
                          diagnostics: solver.GenerationDiagnostics) -> None:
    if status == "cancelled":
        reason = "cancelled_by_user"
    elif status == "failed":
        reason = diagnostics.reason
    elif diagnostics.checks or diagnostics.unplaced_hours:
        reason = "incomplete_coverage"
    else:
        reason = "none"
    logger.log(
        logging.INFO if reason == "none" else logging.WARNING,
        "event=generation_finished job_id=%s status=%s reason=%s steps=%s/%s duration_ms=%s "
        "week=%s checks=%s unplaced_hours=%s",
        job_id, status, reason, *progress, round((monotonic() - started) * 1000),
        diagnostics.week, ",".join(diagnostics.checks) or "-", diagnostics.unplaced_hours,
    )


@router.get("/generate_schedule/preflight")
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


@router.get("/generation-jobs")
def read_generation_jobs(limit: int = 20, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    limit = max(1, min(100, limit))
    rows = db.query(models.GenerationJob).order_by(models.GenerationJob.id.desc()).limit(limit).all()
    return [generation_job_status(row) for row in rows]


def generation_job_status(job: models.GenerationJob) -> dict:
    return {
        "id": job.id,
        "term_number": job.term_number,
        "status": job.status,
        "completed": job.completed,
        "total": job.total,
        "message": job.message,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


@router.get("/generation-jobs/{job_id}")
def read_generation_job(job_id: int, response: Response, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    job = db.get(models.GenerationJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Задание генерации не найдено.")
    response.headers["Cache-Control"] = "no-store"
    return generation_job_status(job)


@router.post("/generate_schedule/", response_model=schemas.GenerateResponse)
def trigger_generation(approve_adjustments: bool = False, force: bool = False, term_number: Optional[int] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, group_ids: Annotated[list[int] | None, Query()] = None, current: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if term_number is not None and term_number < 1:
        raise HTTPException(status_code=400, detail="Укажите положительный номер семестра")
    lock = acquire_generation_lock(db)
    if lock is None:
        raise HTTPException(status_code=409, detail="Генерация уже выполняется")
    job = None
    job_id = None
    result_recorded = False
    started = monotonic()
    diagnostics = solver.GenerationDiagnostics()
    progress = [0, 0]
    phase = "create"

    def report(completed, total):
        progress[:] = [completed, total]

    try:
        job = create_generation_job(db, term_number, current.id)
        job_id = job.id
        phase = "start"
        job.status = "running"; job.started_at = utc_now(); db.commit()
        logger.info("event=generation_started job_id=%s mode=sync", job_id)
        phase = "solve"
        success, msg = solver.trigger_global_generation(db, approve_adjustments=approve_adjustments, term_number=term_number, academic_year_id=academic_year_id, start_date=start_date, end_date=end_date, group_ids=group_ids, force=force, progress=report, diagnostics=diagnostics)
        phase = "persist_result"
        if not success:
            db.rollback()
        finish_generation_job(job, "completed" if success else "failed", msg)
        db.commit()
        result_recorded = True
        log_generation_result(job_id, "completed" if success else "failed", started, progress, diagnostics)
        if not success:
            raise HTTPException(status_code=400, detail=msg)
        return {"status": "success", "message": msg}
    except Exception:
        if not result_recorded:
            logger.exception("event=generation_failed job_id=%s phase=%s steps=%s/%s",
                             job_id, phase, *progress)
        db.rollback()
        if job_id is not None and not result_recorded:
            try:
                failed_job = db.get(models.GenerationJob, job_id)
                if failed_job:
                    finish_generation_job(failed_job, "failed", "Ошибка генерации расписания")
                    db.commit()
            except Exception:
                db.rollback()
                logger.exception("event=generation_failure_status_not_saved job_id=%s", job_id)
        raise
    finally:
        lock.close()


@router.post("/generation-jobs/{job_id}/cancel")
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


@router.post("/generate_schedule/stream")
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
        phase = "start"
        started = monotonic()
        diagnostics = solver.GenerationDiagnostics()
        result = {"type": "result", "ok": False, "message": "Ошибка генерации расписания"}
        try:
            worker_db = database.SessionLocal()
            row = worker_db.get(models.GenerationJob, job_id)
            row.status = "running"
            row.started_at = utc_now()
            worker_db.commit()
            logger.info("event=generation_started job_id=%s mode=stream", job_id)
            record_request_audit(owner_id, "POST", "/generate_schedule/stream", 200)

            def report(completed, total):
                progress_state[:] = [completed, total]
                updates.put({"type": "progress", "completed": completed, "total": total})

            phase = "solve"
            connection = worker_db.connection()
            if connection.dialect.name == "sqlite":
                # Keep SQLite from taking an exclusive lock when the dirty page cache
                # fills. Status and cancellation requests need to read during solving.
                connection.detach()
                connection.exec_driver_sql("PRAGMA cache_spill=OFF")
            success, message = solver.trigger_global_generation(
                worker_db, term_number=term_number, progress=report, academic_year_id=academic_year_id,
                start_date=start_date, end_date=end_date, group_ids=group_ids, force=force,
                control=control, group_settings=settings, diagnostics=diagnostics,
            )
            phase = "persist_result"
            cancelled = False
            status = "completed"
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
                status = "cancelled" if cancelled else "failed"
                finish_generation_job(row, status, message)
                row.completed, row.total = progress_state
                worker_db.commit()
            result = {"type": "result", "ok": success, "cancelled": cancelled, "message": message}
            log_generation_result(job_id, status, started, progress_state, diagnostics)
        except Exception:
            control.finish()
            logger.exception("event=generation_failed job_id=%s phase=%s steps=%s/%s",
                             job_id, phase, *progress_state)
            if worker_db is not None:
                try:
                    worker_db.rollback()
                    row = worker_db.get(models.GenerationJob, job_id)
                    if row:
                        finish_generation_job(row, "failed", result["message"])
                        worker_db.commit()
                except Exception:
                    logger.exception("event=generation_failure_status_not_saved job_id=%s", job_id)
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
        logger.exception("event=generation_failed job_id=%s phase=worker_start", job_id)
        try:
            job.status = "failed"
            job.message, job.finished_at = "Не удалось запустить генерацию", utc_now()
            db.commit()
        except Exception:
            logger.exception("event=generation_failure_status_not_saved job_id=%s", job_id)
        finally:
            generation_controls.pop(job_id, None)
            lock.close()
        raise
    return StreamingResponse(events(), media_type="application/x-ndjson", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "X-Generation-Job-Id": str(job_id),
    })
