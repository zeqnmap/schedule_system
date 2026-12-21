"""Academic years and days when teaching is suspended."""

from contextlib import contextmanager
from datetime import date, timedelta
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import and_, delete, exists, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import database, models, schemas, solver
from ..data_access import remove_entries_for_dates
from ..security import can_manage_schedule, require_admin, require_user
from ..services.academic_calendar import calendar_week_for_date, ensure_lessons_fit_calendar

router = APIRouter()


def academic_year_is_deletable():
    year = models.AcademicYear
    dependent_models = (
        models.GroupTerm, models.CoursePlan, models.ScheduleEntry,
        models.AcademicDayOff, models.GroupBreakDay, models.TeacherVacation,
    )
    return and_(
        year.is_active.is_(False),
        ~exists().where(models.ArchivedWeek.academic_year_id == year.id, models.ArchivedWeek.is_archived.is_(True)),
        *(~exists().where(model.academic_year_id == year.id) for model in dependent_models),
        *(~exists().where(table.c.academic_year_id == year.id) for table in models.YEAR_CATALOG_TABLES.values()),
    )


@router.get("/academic-years/", response_model=List[schemas.AcademicYearListItem])
def read_academic_years(current: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    year = models.AcademicYear
    rows = db.query(year, academic_year_is_deletable()).order_by(year.start_date.desc(), year.id.desc())
    can_manage = can_manage_schedule(current)
    return [
        schemas.AcademicYearListItem(
            **schemas.AcademicYearOut.model_validate(item).model_dump(),
            can_delete=can_manage and deletable,
        )
        for item, deletable in rows
    ]


def set_active_academic_year(db: Session, year_id: int) -> None:
    db.query(models.AcademicYear).filter(
        or_(models.AcademicYear.id == year_id, models.AcademicYear.is_active.is_(True)),
    ).update({models.AcademicYear.is_active: models.AcademicYear.id == year_id}, synchronize_session=False)


def validate_academic_year_dates(db: Session, year: models.AcademicYear, start_date: date, end_date: date) -> None:
    terms_query = db.query(models.GroupTerm).filter_by(academic_year_id=year.id)
    lessons = db.query(models.ScheduleEntry).filter(or_(
        models.ScheduleEntry.academic_year_id == year.id,
        models.ScheduleEntry.term_id.in_(terms_query.with_entities(models.GroupTerm.id)),
    ))
    archives = db.query(models.ArchivedWeek).filter_by(academic_year_id=year.id, is_archived=True)
    week_start_changed = start_date - timedelta(days=start_date.weekday()) != solver.calendar_date_for_slot(year, 1, 0)
    if week_start_changed and (
        lessons.with_entities(models.ScheduleEntry.id).first() or archives.with_entities(models.ArchivedWeek.id).first()
    ):
        raise HTTPException(
            status_code=409,
            detail="Новое начало учебного года изменит нумерацию недель. В году есть занятия или архивные недели, поэтому требуется отдельный пересчёт расписания.",
        )
    ensure_lessons_fit_calendar(lessons, year, start_date, end_date, "учебного года")

    last_week = calendar_week_for_date(start_date, end_date)
    outside_archive = archives.filter(models.ArchivedWeek.week_number > last_week).first()
    if outside_archive:
        raise HTTPException(status_code=409, detail=f"Архивная неделя №{outside_archive.week_number} окажется за пределами учебного года.")

    for term in terms_query:
        term_start = term.start_date or max(year.start_date, solver.calendar_date_for_slot(year, term.start_week, 0))
        term_end = term.end_date or min(year.end_date, solver.calendar_date_for_slot(year, term.start_week + term.weeks - 1, 6))
        if not start_date <= term_start <= term_end <= end_date:
            group = term.group.number if term.group else term.group_id
            raise HTTPException(status_code=409, detail=f"Семестр «{term.name}» группы {group} окажется за пределами учебного года.")
        if week_start_changed:
            term.start_week = calendar_week_for_date(start_date, term_start)
            term.weeks = calendar_week_for_date(start_date, term_end) - term.start_week + 1
            term.start_date, term.end_date = term_start, term_end


@router.post("/academic-years/", response_model=schemas.AcademicYearOut)
def create_academic_year(data: schemas.AcademicYearCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    name = data.name.strip()
    if not name or data.end_date < data.start_date:
        raise HTTPException(status_code=400, detail="Проверьте название и даты учебного года")
    if db.query(models.AcademicYear).filter(models.AcademicYear.name == name).first():
        raise HTTPException(status_code=409, detail="Такой учебный год уже существует")
    if data.is_active:
        db.query(models.AcademicYear).update({models.AcademicYear.is_active: False}, synchronize_session=False)
    year = models.AcademicYear(name=name, start_date=data.start_date, end_date=data.end_date, is_active=data.is_active)
    db.add(year); db.commit(); db.refresh(year)
    return year


@router.put("/academic-years/{year_id}", response_model=schemas.AcademicYearOut)
def update_academic_year(year_id: int, data: schemas.AcademicYearCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    year = db.query(models.AcademicYear).filter_by(id=year_id).first()
    if not year: raise HTTPException(status_code=404, detail="Учебный год не найден")
    if data.end_date < data.start_date: raise HTTPException(status_code=400, detail="Дата окончания раньше даты начала")
    duplicate = db.query(models.AcademicYear).filter(models.AcademicYear.name == data.name.strip(), models.AcademicYear.id != year_id).first()
    if duplicate: raise HTTPException(status_code=409, detail="Такой учебный год уже существует")
    if (data.start_date, data.end_date) != (year.start_date, year.end_date):
        validate_academic_year_dates(db, year, data.start_date, data.end_date)
    if "is_active" in data.model_fields_set:
        if data.is_active:
            set_active_academic_year(db, year_id)
        else:
            year.is_active = False
    year.name, year.start_date, year.end_date = data.name.strip(), data.start_date, data.end_date
    db.commit(); db.refresh(year); return year


@router.post("/academic-years/{year_id}/activate", response_model=schemas.AcademicYearOut)
def activate_academic_year(year_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    year = db.query(models.AcademicYear).filter_by(id=year_id).first()
    if not year: raise HTTPException(status_code=404, detail="Учебный год не найден")
    set_active_academic_year(db, year_id)
    db.commit(); db.refresh(year); return year


@router.delete("/academic-years/{year_id}", status_code=204)
def delete_academic_year(year_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    year = models.AcademicYear
    archives = models.ArchivedWeek
    # Keep released-lock cleanup and removal of the year in one transaction.
    statement = delete(year).where(year.id == year_id, academic_year_is_deletable()).returning(year.id)
    try:
        db.execute(delete(archives).where(archives.academic_year_id == year_id, archives.is_archived.is_not(True)))
        deleted_id = db.execute(statement).scalar_one_or_none()
        if deleted_id is None:
            existing = db.get(year, year_id)
            is_active = existing is not None and existing.is_active
            db.rollback()
            if existing is None:
                raise HTTPException(status_code=404, detail="Учебный год не найден.")
            if is_active:
                raise HTTPException(status_code=409, detail="Активный учебный год удалить нельзя.")
            raise HTTPException(status_code=409, detail="В учебном году есть связанные данные.")
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(status_code=409, detail="В учебном году есть связанные данные.") from error
    return Response(status_code=204)


@contextmanager
def calendar_write(db: Session):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    try:
        yield
        db.commit()
    except Exception:
        db.rollback()
        raise


@router.get("/academic-days-off/", response_model=List[schemas.AcademicDayOffOut])
def read_academic_days_off(academic_year_id: int, db: Session = Depends(database.get_db)):
    return db.query(models.AcademicDayOff).filter_by(academic_year_id=academic_year_id).order_by(models.AcademicDayOff.day_date).all()


@router.post("/academic-days-off/", response_model=schemas.AcademicDayOffOut)
def create_academic_day_off(data: schemas.AcademicDayOffCreate, response: Response, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    with calendar_write(db):
        year = db.get(models.AcademicYear, data.academic_year_id)
        if not year or data.day_date < year.start_date or data.day_date > year.end_date:
            raise HTTPException(status_code=400, detail="Дата должна находиться внутри выбранного учебного года")
        day_off = db.query(models.AcademicDayOff).filter_by(
            academic_year_id=year.id, day_date=data.day_date,
        ).first()
        if day_off is None:
            removed = remove_entries_for_dates(db, year.id, data.day_date, data.day_date)
            day_off = models.AcademicDayOff(**data.model_dump())
            db.add(day_off)
            response.headers["X-Removed-Schedule-Entries"] = str(removed)
    db.refresh(day_off)
    return day_off


@router.delete("/academic-days-off/{day_off_id}")
def delete_academic_day_off(day_off_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    day_off = db.query(models.AcademicDayOff).filter_by(id=day_off_id).first()
    if not day_off:
        raise HTTPException(status_code=404, detail="Выходной не найден")
    db.delete(day_off); db.commit()
    return {"ok": True}


@router.get("/group-break-days/", response_model=List[schemas.GroupBreakDayOut])
def read_group_break_days(group_id: int, academic_year_id: int, db: Session = Depends(database.get_db)):
    return db.query(models.GroupBreakDay).filter_by(
        group_id=group_id, academic_year_id=academic_year_id
    ).order_by(models.GroupBreakDay.day_date).all()


@router.post("/group-break-days/", response_model=schemas.GroupBreakDayOut)
def create_group_break_day(data: schemas.GroupBreakDayCreate, response: Response, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    with calendar_write(db):
        group = db.query(models.Group).filter_by(id=data.group_id).first()
        year = db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first()
        if not group or not year:
            raise HTTPException(status_code=404, detail="Группа или учебный год не найдены")
        in_group_term = db.query(models.GroupTerm).filter(
            models.GroupTerm.group_id == data.group_id,
            models.GroupTerm.academic_year_id == data.academic_year_id,
            models.GroupTerm.start_date <= data.day_date,
            models.GroupTerm.end_date >= data.day_date,
        ).first()
        if not in_group_term:
            raise HTTPException(status_code=400, detail="Дата должна находиться в одном из семестров выбранной группы")
        existing = db.query(models.GroupBreakDay).filter_by(
            group_id=data.group_id, academic_year_id=data.academic_year_id, day_date=data.day_date
        ).first()
        if existing:
            return existing
        item = models.GroupBreakDay(**data.model_dump())
        db.add(item)
        removed = remove_entries_for_dates(
            db, data.academic_year_id, data.day_date, data.day_date, group_id=data.group_id
        )
        response.headers["X-Removed-Schedule-Entries"] = str(removed)
        return item


@router.post("/group-break-days/range/", response_model=List[schemas.GroupBreakDayOut])
def create_group_break_range(data: schemas.GroupBreakRangeCreate, response: Response, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    with calendar_write(db):
        group = db.query(models.Group).filter_by(id=data.group_id).first()
        year = db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first()
        if not group or not year:
            raise HTTPException(status_code=404, detail="Группа или учебный год не найдены")

        start_date, end_date = sorted((data.start_date, data.end_date))
        terms = db.query(models.GroupTerm).filter_by(
            group_id=data.group_id, academic_year_id=data.academic_year_id
        ).all()
        if not terms:
            raise HTTPException(status_code=400, detail="Для выбранной группы нет семестров в этом учебном году")

        common_days_off = {
            item.day_date for item in db.query(models.AcademicDayOff).filter_by(academic_year_id=data.academic_year_id).all()
        }
        existing_dates = {
            item.day_date for item in db.query(models.GroupBreakDay).filter_by(
                group_id=data.group_id, academic_year_id=data.academic_year_id
            ).all()
        }
        new_items, removed = [], 0
        current = start_date
        while current <= end_date:
            in_term = any(term.start_date <= current <= term.end_date for term in terms)
            is_working_day = current.weekday() != 6 and (group.has_saturday or current.weekday() != 5)
            if in_term and is_working_day and current not in common_days_off and current not in existing_dates:
                item = models.GroupBreakDay(
                    academic_year_id=data.academic_year_id,
                    group_id=data.group_id,
                    day_date=current,
                    title=data.title or "Перерыв группы",
                )
                db.add(item)
                new_items.append(item)
                removed += remove_entries_for_dates(db, data.academic_year_id, current, current, group_id=data.group_id)
            current += timedelta(days=1)

        if not new_items:
            raise HTTPException(status_code=400, detail="В выбранном диапазоне нет доступных учебных дней")
        response.headers["X-Removed-Schedule-Entries"] = str(removed)
        response.headers["X-Added-Group-Break-Days"] = str(len(new_items))
        return new_items


@router.delete("/group-break-days/{break_day_id}")
def delete_group_break_day(break_day_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    item = db.query(models.GroupBreakDay).filter_by(id=break_day_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Перерыв группы не найден")
    db.delete(item); db.commit()
    return {"ok": True}
