"""Teachers, absences, and workload endpoints."""

from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from .. import database, models, schemas
from ..data_access import remove_entries_for_dates
from ..security import require_admin, require_user
from ..services.teacher_workload import scheduled_week_workload, summarize_workload
from ..services.year_catalog import ensure_no_catalog_links, require_active_catalog_year, year_resource_ids

router = APIRouter()


@router.post("/teachers/", response_model=schemas.TeacherOut)
def create_teacher(teacher: schemas.TeacherCreate, academic_year_id: Optional[int] = None, active_only: bool = False,
                   _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if active_only:
        db.connection().execute(text("BEGIN IMMEDIATE"))
        require_active_catalog_year(db, academic_year_id)
    if academic_year_id is not None and db.get(models.AcademicYear, academic_year_id) is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    db_teacher = models.Teacher(**teacher.model_dump())
    db.add(db_teacher)
    if academic_year_id is not None:
        db.flush()
        db.execute(models.YEAR_CATALOG_TABLES["teachers"].insert().values(
            academic_year_id=academic_year_id, resource_id=db_teacher.id,
        ))
    db.commit()
    db.refresh(db_teacher)
    # Ручное добавление room_name для ответа
    room = db.query(models.Room).filter(models.Room.id == db_teacher.room_id).first()
    db_teacher.room_name = room.name if room else None
    return db_teacher


@router.get("/teachers/", response_model=List[schemas.TeacherOut])
def read_teachers(skip: int = 0, limit: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    teacher = models.Teacher
    query = db.query(teacher)
    if academic_year_id is not None:
        query = query.filter(teacher.id.in_(year_resource_ids("teachers", academic_year_id)))
    teachers = query.order_by(teacher.id).offset(skip).limit(limit).all()
    rooms_dict = {r.id: r.name for r in db.query(models.Room).all()}
    for t in teachers:
        t.room_name = rooms_dict.get(t.room_id)
    return teachers


@router.put("/teachers/{teacher_id}", response_model=schemas.TeacherOut)
def update_teacher(teacher_id: int, teacher_data: schemas.TeacherCreate, academic_year_id: Optional[int] = None,
                   active_only: bool = False, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    query = db.query(models.Teacher).filter(models.Teacher.id == teacher_id)
    if active_only:
        db.connection().execute(text("BEGIN IMMEDIATE"))
        require_active_catalog_year(db, academic_year_id)
        query = query.filter(models.Teacher.id.in_(year_resource_ids("teachers", academic_year_id)))
    teacher = query.first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Преподаватель не найден")
    for key, value in teacher_data.model_dump().items(): setattr(teacher, key, value)
    db.commit()
    db.refresh(teacher)
    room = db.query(models.Room).filter(models.Room.id == teacher.room_id).first()
    teacher.room_name = room.name if room else None
    return teacher


@router.put("/teachers/{teacher_id}/vacation-weeks", response_model=schemas.TeacherOut)
def update_teacher_vacation_weeks(teacher_id: int, data: schemas.TeacherVacationWeeks, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    teacher = db.query(models.Teacher).filter(models.Teacher.id == teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Преподаватель не найден")
    weeks = sorted({int(week) for week in data.weeks if 1 <= int(week) <= 52})
    teacher.vacation_weeks = ",".join(map(str, weeks))
    db.commit()
    db.refresh(teacher)
    room = db.query(models.Room).filter(models.Room.id == teacher.room_id).first()
    teacher.room_name = room.name if room else None
    return teacher


@router.get("/teacher-vacations/", response_model=List[schemas.TeacherVacationOut])
def read_teacher_vacations(teacher_id: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    query = db.query(models.TeacherVacation)
    if teacher_id:
        query = query.filter(models.TeacherVacation.teacher_id == teacher_id)
    if academic_year_id:
        query = query.filter(models.TeacherVacation.academic_year_id == academic_year_id)
    return query.order_by(models.TeacherVacation.start_date).all()


@router.post("/teacher-vacations/", response_model=schemas.TeacherVacationOut)
def create_teacher_vacation(data: schemas.TeacherVacationCreate, response: Response, active_only: bool = False,
                            _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    if active_only:
        require_active_catalog_year(db, data.academic_year_id)
    if data.end_date < data.start_date:
        raise HTTPException(status_code=400, detail="Дата окончания отпуска раньше даты начала")
    year = db.get(models.AcademicYear, data.academic_year_id)
    if year is None or db.get(models.Teacher, data.teacher_id) is None:
        raise HTTPException(status_code=404, detail="Преподаватель или учебный год не найден")
    if active_only:
        if data.start_date < year.start_date or data.end_date > year.end_date:
            raise HTTPException(status_code=400, detail="Даты отпуска должны быть в пределах учебного года")
        teacher = models.Teacher
        if not db.query(teacher.id).filter(
            teacher.id == data.teacher_id, teacher.id.in_(year_resource_ids("teachers", year.id)),
        ).first():
            raise HTTPException(status_code=409, detail="Преподаватель не входит в активный учебный год")
    vacation = models.TeacherVacation(**data.model_dump())
    db.add(vacation)
    removed = remove_entries_for_dates(db, data.academic_year_id, data.start_date, data.end_date, data.teacher_id)
    db.commit(); db.refresh(vacation); response.headers["X-Removed-Schedule-Entries"] = str(removed)
    return vacation


@router.delete("/teacher-vacations/{vacation_id}")
def delete_teacher_vacation(vacation_id: int, active_only: bool = False,
                            _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    vacation = db.get(models.TeacherVacation, vacation_id)
    if not vacation:
        raise HTTPException(status_code=404, detail="Период отпуска не найден")
    if active_only:
        require_active_catalog_year(db, vacation.academic_year_id)
    db.delete(vacation); db.commit()
    return {"ok": True}


@router.delete("/teachers/{teacher_id}")
def delete_teacher(teacher_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    teacher = db.query(models.Teacher).filter_by(id=teacher_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Преподаватель не найден")
    ensure_no_catalog_links(db, "teachers", teacher_id)
    if db.query(models.CoursePlan).filter(or_(models.CoursePlan.teacher_id == teacher_id, models.CoursePlan.teacher2_id == teacher_id)).first():
        raise HTTPException(status_code=409, detail="Преподаватель используется в учебном плане")
    if db.query(models.ScheduleEntry).filter(or_(models.ScheduleEntry.teacher_id == teacher_id, models.ScheduleEntry.teacher2_id == teacher_id)).first():
        raise HTTPException(status_code=409, detail="Преподаватель используется в расписании")
    if db.query(models.CuratorHour).filter_by(teacher_id=teacher_id).first() or db.query(models.Group).filter_by(curator_teacher_id=teacher_id).first() or db.query(models.GroupCuratorHourOverride).filter_by(teacher_id=teacher_id).first():
        raise HTTPException(status_code=409, detail="Преподаватель назначен куратором")
    if db.query(models.TeacherVacation).filter_by(teacher_id=teacher_id).first():
        raise HTTPException(status_code=409, detail="Для преподавателя указан период отпуска")
    db.delete(teacher)
    db.commit()
    return {"ok": True}


@router.get("/teachers-workload/week")
def get_teachers_week_workload(week_start: date, academic_year_id: Optional[int] = None, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    if week_start.weekday() != 0:
        raise HTTPException(status_code=400, detail="Начало недели должно приходиться на понедельник")
    if academic_year_id is not None and db.get(models.AcademicYear, academic_year_id) is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    return scheduled_week_workload(db, week_start, academic_year_id)


@router.get("/teachers-workload/")
def get_teachers_workload(
    academic_year_id: Optional[int] = None,
    term_number: Optional[int] = Query(default=None, ge=1),
    db: Session = Depends(database.get_db),
):
    years = db.query(models.AcademicYear)
    default_year = years.order_by(
        models.AcademicYear.is_active.desc(), models.AcademicYear.start_date.desc(),
        models.AcademicYear.id.desc(),
    ).first()
    year = default_year if academic_year_id is None else db.get(models.AcademicYear, academic_year_id)
    if academic_year_id is not None and year is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    return summarize_workload(db, year, term_number, year is not None and year == default_year)
