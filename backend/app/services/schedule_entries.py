"""Validate lesson dates, plans, and resource assignments."""

from datetime import date, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .. import models, schemas
from ..data_access import (
    common_curator_hour_filter,
    group_has_classes_on_date,
    in_academic_year,
    plan_scope,
    PlanAssignments,
)
from .academic_calendar import ensure_week_editable
from .schedule_validation import entry_room_names

def schedule_slot_entries(db: Session, academic_year_id: int, week_number: int,
                          day_of_week: int, time_slot: int, exclude_entry_id: int | None = None):
    entry = models.ScheduleEntry
    query = db.query(entry).filter(
        in_academic_year(entry, academic_year_id),
        entry.week_number == week_number,
        entry.day_of_week == day_of_week,
        entry.time_slot == time_slot,
    )
    if exclude_entry_id is not None:
        query = query.filter(entry.id != exclude_entry_id)
    return query.all()


def slot_teacher_subjects(entries):
    subjects_by_teacher = {}
    for entry in entries:
        for teacher_id in (entry.teacher_id, entry.teacher2_id):
            if teacher_id:
                subjects_by_teacher.setdefault(teacher_id, set()).add(entry.subject_name)
    return subjects_by_teacher


def teacher_works_on_day(teacher, day_of_week: int) -> bool:
    try:
        working_days = {int(value.strip()) for value in (teacher.working_days or "1,2,3,4,5").split(",")}
    except (AttributeError, TypeError, ValueError):
        working_days = {1, 2, 3, 4, 5}
    return day_of_week in working_days and teacher.is_active and not teacher.on_vacation and not teacher.is_sick


def teacher_is_on_vacation(teacher, week_number: int) -> bool:
    try:
        vacation_weeks = {int(value.strip()) for value in (teacher.vacation_weeks or "").split(",") if value.strip()}
    except (AttributeError, TypeError, ValueError):
        vacation_weeks = set()
    return week_number in vacation_weeks


def entry_calendar_date(data: schemas.ScheduleEntryBase, db: Session) -> Optional[date]:
    year = db.query(models.AcademicYear).filter_by(id=data.academic_year_id).first() if data.academic_year_id else None
    if not year:
        if data.schedule_date:
            raise HTTPException(status_code=400, detail="Для проверки даты занятия укажите учебный год")
        return None
    monday = year.start_date - timedelta(days=year.start_date.isoweekday() - 1)
    expected = monday + timedelta(days=(data.week_number - 1) * 7 + data.day_of_week - 1)
    if data.schedule_date and data.schedule_date != expected:
        raise HTTPException(status_code=400, detail="Дата занятия не соответствует выбранной неделе и дню")
    return expected


def is_teacher_on_date_vacation(teacher_id: int, academic_year_id: Optional[int], target_date: Optional[date], db: Session) -> bool:
    if not target_date or not academic_year_id:
        return False
    return db.query(models.TeacherVacation).filter(
        models.TeacherVacation.teacher_id == teacher_id,
        models.TeacherVacation.academic_year_id == academic_year_id,
        models.TeacherVacation.start_date <= target_date,
        models.TeacherVacation.end_date >= target_date,
    ).first() is not None


def validate_schedule_entry(data: schemas.ScheduleEntryCreate, db: Session, exclude_entry_id: Optional[int] = None):
    term = None
    if data.term_id is not None:
        term = db.query(models.GroupTerm).filter_by(id=data.term_id, group_id=data.group_id).first()
        if term is None:
            raise HTTPException(status_code=400, detail="Выбранный семестр не принадлежит этой группе")
        if data.academic_year_id not in (None, term.academic_year_id):
            raise HTTPException(status_code=400, detail="Выбранный семестр относится к другому учебному году")
        data.academic_year_id = term.academic_year_id

    ensure_week_editable(data.group_id, data.week_number, data.academic_year_id, db)
    target_date = entry_calendar_date(data, db)
    data.schedule_date = target_date
    if term and target_date:
        if target_date < term.start_date or target_date > term.end_date:
            raise HTTPException(status_code=409, detail="Дата занятия находится за пределами выбранного семестра")
        if term.weekly_hours_limit is not None:
            lessons = db.query(models.ScheduleEntry).filter_by(
                term_id=term.id, group_id=term.group_id, week_number=data.week_number,
            )
            if exclude_entry_id is not None:
                lessons = lessons.filter(models.ScheduleEntry.id != exclude_entry_id)
            if lessons.count() >= term.weekly_hours_limit:
                raise HTTPException(status_code=409, detail=f"У группы уже есть {term.weekly_hours_limit} учебных часов на этой неделе")
    if target_date and target_date.isoweekday() == 7:
        raise HTTPException(status_code=409, detail="В воскресенье занятия не проводятся")
    if target_date and data.academic_year_id and db.query(models.AcademicDayOff).filter_by(academic_year_id=data.academic_year_id, day_date=target_date).first():
        raise HTTPException(status_code=409, detail="Эта дата объявлена общим выходным")
    if target_date and data.academic_year_id and db.query(models.GroupBreakDay).filter_by(
        academic_year_id=data.academic_year_id, group_id=data.group_id, day_date=target_date
    ).first():
        raise HTTPException(status_code=409, detail="Для этой группы установлен перерыв на выбранную дату")
    teacher_ids = {teacher_id for teacher_id in (data.teacher_id, data.teacher2_id) if teacher_id}
    requested_rooms = {name for name in entry_room_names(data) if name != "Без кабинета"}
    if data.room2_name and data.room_name.strip() == data.room2_name.strip():
        raise HTTPException(status_code=400, detail="Выберите разные кабинеты для занятия")
    selected_teachers = db.query(models.Teacher).filter(models.Teacher.id.in_(teacher_ids)).all()
    if len(selected_teachers) != len(teacher_ids):
        raise HTTPException(status_code=400, detail="Выбранный преподаватель не найден")
    for teacher in selected_teachers:
        if not teacher_works_on_day(teacher, data.day_of_week):
            raise HTTPException(status_code=409, detail=f"Преподаватель {teacher.name} не работает в выбранный день")
        if teacher_is_on_vacation(teacher, data.week_number):
            raise HTTPException(status_code=409, detail=f"Преподаватель {teacher.name} находится в отпуске на этой неделе")
        if is_teacher_on_date_vacation(teacher.id, data.academic_year_id, target_date, db):
            raise HTTPException(status_code=409, detail=f"Преподаватель {teacher.name} находится в отпуске в эту дату")
    blocked_hours = db.query(models.CuratorHour).filter(
        or_(common_curator_hour_filter(), models.CuratorHour.group_id == data.group_id),
        models.CuratorHour.day_of_week == data.day_of_week,
        models.CuratorHour.is_active.is_(True),
        models.CuratorHour.time_slot <= data.time_slot,
        models.CuratorHour.time_slot + models.CuratorHour.duration > data.time_slot,
    ).all()
    hidden_hour_ids = {
        item.curator_hour_id for item in db.query(models.GroupCuratorHourOverride).filter_by(
            group_id=data.group_id, schedule_date=target_date, is_hidden=True
        ).all()
    }
    blocked = next((item for item in blocked_hours if item.id not in hidden_hour_ids), None)
    if blocked:
        raise HTTPException(status_code=409, detail="Этот слот заблокирован кураторским часом")
    group = db.query(models.Group).filter_by(id=data.group_id).first()
    if group and data.day_of_week == 6 and not group.has_saturday:
        raise HTTPException(status_code=409, detail="Для этой группы суббота не включена")
    same_time_curators = db.query(models.CuratorHour).filter(
        models.CuratorHour.is_active.is_(True),
        models.CuratorHour.day_of_week == data.day_of_week,
        models.CuratorHour.time_slot <= data.time_slot,
        models.CuratorHour.time_slot + models.CuratorHour.duration > data.time_slot,
    ).all()
    curator_overrides = {
        (item.group_id, item.curator_hour_id): item
        for item in db.query(models.GroupCuratorHourOverride).filter_by(schedule_date=target_date).all()
    }
    curator_room_occupancy = {}
    for hour in same_time_curators:
        target_groups = db.query(models.Group).all() if not hour.group_id else db.query(models.Group).filter_by(id=hour.group_id).all()
        for curator_group in target_groups:
            if not group_has_classes_on_date(db, curator_group.id, data.academic_year_id, target_date):
                continue
            override = curator_overrides.get((curator_group.id, hour.id))
            if override and override.is_hidden:
                continue
            curator_teacher = override.teacher_id if override and override.teacher_id is not None else (hour.teacher_id or curator_group.curator_teacher_id)
            curator_room = override.room_name if override and override.room_name is not None else (hour.room_name or curator_group.curator_room_name)
            if curator_teacher in teacher_ids:
                raise HTTPException(status_code=409, detail="Преподаватель занят кураторским часом")
            if curator_room and curator_room.strip() != "Без кабинета":
                room_name = curator_room.strip()
                curator_room_occupancy[room_name] = curator_room_occupancy.get(room_name, 0) + 1
    entries = schedule_slot_entries(
        db, data.academic_year_id, data.week_number, data.day_of_week, data.time_slot, exclude_entry_id,
    )
    if any(entry.group_id == data.group_id for entry in entries):
        raise HTTPException(status_code=409, detail="У группы уже есть занятие в этот день и этот урок")
    teacher_subjects = slot_teacher_subjects(entries)
    busy_teachers = teacher_ids & teacher_subjects.keys()
    if busy_teachers:
        plan = db.query(models.CoursePlan).filter_by(
            id=data.overlap_plan_id, group_id=data.group_id, term_id=data.term_id, subject_name=data.subject_name,
        ).first() if data.overlap_plan_id else None
        if (not plan or not busy_teachers <= {plan.teacher_id, plan.teacher2_id}
                or any(teacher_subjects[teacher_id] != {data.subject_name} for teacher_id in busy_teachers)):
            raise HTTPException(status_code=409, detail="Преподаватель уже занят в этот день и этот урок")
    for room_name in requested_rooms:
        occupied = [entry for entry in entries if room_name in entry_room_names(entry)]
        room = db.query(models.Room).filter_by(name=room_name).first()
        capacity = max(1, int(room.max_simultaneous_groups or 1)) if room else 1
        if len(occupied) + curator_room_occupancy.get(room_name, 0) >= capacity:
            raise HTTPException(
                status_code=409,
                detail=f"Кабинет {room_name} уже достиг лимита: {capacity} групп(ы) одновременно",
            )


def assign_schedule_entry_plan(data: schemas.ScheduleEntryCreate, db: Session):
    plans = db.query(models.CoursePlan).filter_by(
        group_id=data.group_id, term_id=data.term_id, subject_name=data.subject_name,
    ).all()
    assignments = PlanAssignments(plans)
    if data.plan_id is None and data.overlap_plan_id is not None:
        # Older clients supply the selected plan only when confirming overlap.
        data.plan_id = next(
            (plan.id for plan in plans if plan.id == data.overlap_plan_id and plan_scope(plan) == plan_scope(data)),
            None,
        )
    plan = assignments.for_entry(data)
    if data.plan_id is not None and plan is None:
        raise HTTPException(status_code=400, detail="Учебный план не соответствует группе, предмету или периоду занятия")
    if plan is None and len(assignments.by_scope.get(plan_scope(data), ())) > 1:
        raise HTTPException(status_code=400, detail="Выберите учебный план для занятия")
    data.plan_id = plan.id if plan is not None else None
