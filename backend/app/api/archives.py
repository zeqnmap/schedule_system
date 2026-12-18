"""Archive status and controls for timetable weeks."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import database, models, schemas
from ..security import require_admin, require_user

router = APIRouter()


@router.get("/archived-weeks/status")
def get_archive_status(group_id: int, week_number: int, academic_year_id: int, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    record = db.query(models.ArchivedWeek).filter_by(
        group_id=group_id, week_number=week_number, academic_year_id=academic_year_id
    ).first()
    return {"is_archived": record.is_archived if record else False}


@router.get("/archived-weeks/status-all")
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


@router.post("/archived-weeks/toggle")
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


@router.post("/archived-weeks/toggle-all")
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
