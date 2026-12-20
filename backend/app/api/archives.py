"""Archive status and controls for timetable weeks."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import database, models, schemas
from ..security import require_admin, require_user
from ..services.year_catalog import year_resource_ids

router = APIRouter()


def group_ids_for_year(db: Session, academic_year_id: int) -> list[int]:
    if db.get(models.AcademicYear, academic_year_id) is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    return [row.id for row in db.query(models.Group.id).filter(
        models.Group.id.in_(year_resource_ids("groups", academic_year_id, include_archives=False)),
    )]


@router.get("/archived-weeks/status")
def get_archive_status(group_id: int, week_number: int, academic_year_id: int, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    record = db.query(models.ArchivedWeek).filter_by(
        group_id=group_id, week_number=week_number, academic_year_id=academic_year_id, is_archived=True
    ).first()
    return {"is_archived": record.is_archived if record else False}


@router.get("/archived-weeks/status-all")
def get_archive_status_all(week_number: int, academic_year_id: int, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    """Return whether the selected week is locked for every current group."""
    group_ids = group_ids_for_year(db, academic_year_id)
    if not group_ids:
        return {"is_archived": False, "archived_count": 0, "total_groups": 0}
    archived_count = db.query(models.ArchivedWeek.group_id).filter(
        models.ArchivedWeek.week_number == week_number,
        models.ArchivedWeek.academic_year_id == academic_year_id,
        models.ArchivedWeek.group_id.in_(group_ids),
        models.ArchivedWeek.is_archived.is_(True),
    ).distinct().count()
    return {"is_archived": archived_count == len(group_ids), "archived_count": archived_count, "total_groups": len(group_ids)}


@router.post("/archived-weeks/toggle")
def toggle_archive(data: schemas.ArchivedWeekToggle, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    group_ids = group_ids_for_year(db, data.academic_year_id)
    records = db.query(models.ArchivedWeek).filter_by(
        group_id=data.group_id, week_number=data.week_number, academic_year_id=data.academic_year_id
    ).all()
    is_archived = any(record.is_archived for record in records)
    if not is_archived and data.group_id not in group_ids:
        raise HTTPException(status_code=404, detail="Группа не входит в выбранный учебный год")
    for record in records:
        db.delete(record)
    if not is_archived:
        db.add(models.ArchivedWeek(group_id=data.group_id, week_number=data.week_number,
                                  academic_year_id=data.academic_year_id, is_archived=True))
    db.commit()
    return {"is_archived": not is_archived}


@router.post("/archived-weeks/toggle-all")
def toggle_archive_all(data: schemas.ArchivedWeekAllToggle, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    """Lock/unlock one week for the groups in the selected year atomically."""
    db.connection().execute(text("BEGIN IMMEDIATE"))
    group_ids = group_ids_for_year(db, data.academic_year_id)
    if not group_ids:
        db.rollback()
        return {"is_archived": False, "archived_count": 0, "total_groups": 0}
    records = db.query(models.ArchivedWeek).filter(
        models.ArchivedWeek.week_number == data.week_number,
        models.ArchivedWeek.academic_year_id == data.academic_year_id,
        models.ArchivedWeek.group_id.in_(group_ids),
    ).all()
    archived_groups = {record.group_id for record in records if record.is_archived}
    target_state = len(archived_groups) != len(group_ids)
    if target_state:
        for record in records:
            record.is_archived = True
        recorded_groups = {record.group_id for record in records}
        for group_id in set(group_ids) - recorded_groups:
            db.add(models.ArchivedWeek(group_id=group_id, week_number=data.week_number,
                                      academic_year_id=data.academic_year_id, is_archived=True))
    else:
        for record in records:
            db.delete(record)
    db.commit()
    return {"is_archived": target_state, "archived_count": len(group_ids) if target_state else 0, "total_groups": len(group_ids)}
