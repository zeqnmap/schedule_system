"""Student groups, scheduling settings, and academic periods."""

from datetime import timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, text
from sqlalchemy.orm import Session

from .. import database, models, schemas
from ..data_access import common_curator_hour_filter
from ..security import require_admin, require_user
from ..services.academic_calendar import calendar_week_for_date, ensure_lessons_fit_calendar
from ..services.schedule_validation import entry_room_names
from ..services.year_catalog import ensure_no_catalog_links, year_resource_ids

router = APIRouter()


@router.post("/groups/", response_model=schemas.GroupOut)
def create_group(group: schemas.GroupCreate, create_term: bool = True, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    validate_group_curator_assignment(None, group.curator_teacher_id, group.curator_room_name, db)
    db_group = models.Group(**group.model_dump())
    db.add(db_group)
    db.commit()
    db.refresh(db_group)
    if create_term:
        ensure_group_first_term(db, db_group)
    return db_group


@router.get("/groups/", response_model=List[schemas.GroupOut])
def read_groups(skip: int = 0, limit: Optional[int] = None, academic_year_id: Optional[int] = None, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    group = models.Group
    query = db.query(group)
    if academic_year_id is not None:
        query = query.filter(group.id.in_(year_resource_ids("groups", academic_year_id)))
    return query.order_by(group.id).offset(skip).limit(limit).all()


@router.post("/groups/schedule-settings/", response_model=List[schemas.GroupOut])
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


@router.put("/groups/{group_id}", response_model=schemas.GroupOut)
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


@router.patch("/groups/{group_id}/curator-assignment", response_model=schemas.GroupOut)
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


@router.delete("/groups/{group_id}")
def delete_group(group_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    group = db.get(models.Group, group_id)
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    ensure_no_catalog_links(db, "groups", group_id)
    if db.query(models.CoursePlan.id).filter_by(group_id=group_id).first() or db.query(models.ScheduleEntry.id).filter_by(group_id=group_id).first():
        raise HTTPException(status_code=409, detail="Группа используется в учебных планах или расписании")
    if db.query(models.AlgorithmRule.id).filter_by(group_id=group_id).first():
        raise HTTPException(status_code=409, detail="Сначала уберите правило для этой группы")
    calendar_records = (
        models.GroupTerm, models.GroupBreakDay,
        models.CuratorHour, models.GroupCuratorHourOverride,
    )
    archives = models.ArchivedWeek
    locked_week = db.query(archives.id).filter_by(group_id=group_id, is_archived=True).first()
    if locked_week or any(db.query(model.id).filter_by(group_id=group_id).first() for model in calendar_records):
        raise HTTPException(
            status_code=409,
            detail="Группа используется в календаре. Сначала уберите её семестры, перерывы, архивные недели или кураторские часы.",
        )
    db.execute(delete(archives).where(archives.group_id == group_id, archives.is_archived.is_not(True)))
    db.delete(group)
    db.commit()
    return {"ok": True}


@router.post("/groups/{group_id}/toggle-saturday")
def toggle_group_saturday(group_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter(models.Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    group.has_saturday = not bool(group.has_saturday)
    db.commit()
    db.refresh(group)
    return group


@router.post("/groups/{group_id}/set-weekly-hours")
def set_group_weekly_hours(group_id: int, payload: dict, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    group = db.query(models.Group).filter(models.Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    group.weekly_hours = max(1, min(72, int(payload.get("weekly_hours", 30))))
    db.commit()
    db.refresh(group)
    return group


@router.get("/group-terms/", response_model=List[schemas.GroupTermOut])
def read_group_terms(group_id: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    query = db.query(models.GroupTerm).filter(models.GroupTerm.is_active.is_(True))
    if group_id:
        query = query.filter(models.GroupTerm.group_id == group_id)
    if academic_year_id:
        query = query.filter(models.GroupTerm.academic_year_id == academic_year_id)
    return query.order_by(models.GroupTerm.group_id, models.GroupTerm.term_number).all()


@router.post("/group-terms/", response_model=schemas.GroupTermOut)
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


@router.put("/group-terms/{term_id}", response_model=schemas.GroupTermOut)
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


@router.post("/group-terms/{term_id}/lock", response_model=schemas.GroupTermOut)
def lock_group_term(term_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    term = db.query(models.GroupTerm).filter_by(id=term_id).first()
    if not term: raise HTTPException(status_code=404, detail="Семестр не найден")
    term.is_locked = True
    db.commit(); db.refresh(term)
    return term


@router.delete("/group-terms/{term_id}")
def delete_group_term(term_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    term = db.query(models.GroupTerm).filter_by(id=term_id).first()
    if not term: raise HTTPException(status_code=404, detail="Семестр не найден")
    if term.is_locked: raise HTTPException(status_code=409, detail="Завершённый семестр нельзя удалить")
    if db.query(models.CoursePlan).filter_by(term_id=term_id).first() or db.query(models.ScheduleEntry).filter_by(term_id=term_id).first():
        raise HTTPException(status_code=409, detail="Семестр используется в учебных планах или расписании")
    db.delete(term); db.commit()
    return {"ok": True}
