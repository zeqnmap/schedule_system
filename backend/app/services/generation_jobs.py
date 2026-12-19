"""Generation job state and locking across sessions and processes."""

import threading
from contextlib import ExitStack
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from .. import models, solver
from .audit import utc_now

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


def interrupt_unfinished_generation_jobs(db: Session) -> int:
    """Reconcile the job history only while holding the generation lock."""
    return db.query(models.GenerationJob).filter(models.GenerationJob.status.in_(("queued", "running"))).update(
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
