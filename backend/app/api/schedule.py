"""Timetable queries, lesson editing, and bulk deletion."""

import hmac
import json
from datetime import date
from hashlib import sha256
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .. import database, models, schemas, solver
from ..course_hours import lesson_teacher_ids, supports_automatic_hours, teacher_plan_allocations
from ..data_access import group_has_classes_on_date, in_academic_year, plan_scope, PlanAssignments
from ..schedule_slots import MAX_GRID_SLOTS
from ..security import require_admin, require_user, verify_password
from ..services.academic_calendar import ensure_week_editable
from ..services.generation_jobs import generation_lock
from ..services.schedule_grid import get_default_grid_slots
from ..services.schedule_entries import (
    assign_schedule_entry_plan,
    is_teacher_on_date_vacation,
    schedule_slot_entries,
    slot_teacher_subjects,
    teacher_is_on_vacation,
    teacher_works_on_day,
    validate_schedule_entry,
)
from ..services.schedule_validation import entry_room_names

router = APIRouter()


@router.get("/schedule/grid-settings", response_model=schemas.ScheduleGridSettingsBody)
def get_grid_settings(_: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    return {"default_slots": get_default_grid_slots(db)}


@router.put("/schedule/grid-settings", response_model=schemas.ScheduleGridSettingsBody)
def update_grid_settings(
    settings: schemas.ScheduleGridSettingsBody,
    _: models.User = Depends(require_admin),
    db: Session = Depends(database.get_db),
):
    table = models.ScheduleGridSettings.__table__
    statement = insert(table).values(id=1, default_slots=settings.default_slots)
    db.execute(statement.on_conflict_do_update(
        index_elements=[table.c.id],
        set_={"default_slots": statement.excluded.default_slots},
    ))
    db.commit()
    return settings


@router.get("/schedule/", response_model=List[schemas.ScheduleEntryOut])
def get_schedule(group_id: Optional[int] = None, week_number: int = 1, term_id: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    query = db.query(models.ScheduleEntry).filter(models.ScheduleEntry.week_number == week_number)
    if group_id: query = query.filter(models.ScheduleEntry.group_id == group_id)
    if term_id: query = query.filter(models.ScheduleEntry.term_id == term_id)
    if academic_year_id is not None: query = query.filter(in_academic_year(models.ScheduleEntry, academic_year_id))
    entries = query.order_by(models.ScheduleEntry.day_of_week, models.ScheduleEntry.time_slot).all()
    legacy_groups = {entry.group_id for entry in entries if entry.plan_id is None}
    if not legacy_groups:
        return entries
    plans = db.query(models.CoursePlan).filter(models.CoursePlan.group_id.in_(legacy_groups)).all()
    assignments = PlanAssignments(plans)
    result = []
    for entry in entries:
        out = schemas.ScheduleEntryOut.model_validate(entry)
        if out.plan_id is None:
            plan = assignments.for_entry(entry)
            if plan is not None:
                out.plan_id = plan.id
        result.append(out)
    return result


def schedule_delete_candidates(db: Session, scope: schemas.ScheduleDeleteScope):
    year = db.get(models.AcademicYear, scope.academic_year_id)
    if not year:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    try:
        date_range = solver.generation_date_range(year, scope.start_date, scope.end_date)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    entry = models.ScheduleEntry
    # A legacy row can be attached to the year via its period.
    year_terms = db.query(models.GroupTerm).filter_by(academic_year_id=year.id).all()
    query = db.query(entry).filter(or_(
        entry.academic_year_id == year.id,
        entry.academic_year_id.is_(None) & entry.term_id.in_([term.id for term in year_terms]),
    ))
    if scope.group_ids is not None:
        query = query.filter(entry.group_id.in_(scope.group_ids))
    if scope.term_number is not None:
        query = query.filter(entry.term_id.in_([term.id for term in year_terms if term.term_number == scope.term_number]))
    if scope.mode != "all":
        query = query.filter(entry.is_generated.is_(scope.mode == "generated"))
    if date_range:
        start, end = date_range
        query = query.filter(or_(entry.schedule_date.between(start, end), entry.schedule_date.is_(None)))

    archived = solver.archived_generation_weeks(db, year)
    locked_terms = {term.id for term in year_terms if term.is_locked}
    candidates = []
    for row in query.order_by(entry.id):
        day = row.schedule_date
        if day is None and row.week_number and row.day_of_week:
            day = solver.calendar_date_for_slot(year, row.week_number, row.day_of_week - 1)
        if date_range and (day is None or not date_range[0] <= day <= date_range[1]):
            continue
        protection = None
        if (row.group_id, row.week_number) in archived:
            protection = "archive"
        elif row.term_id in locked_terms:
            protection = "period"
        candidates.append((row, day, protection))
    return candidates


def schedule_delete_preview_token(candidates):
    columns = models.ScheduleEntry.__table__.columns.keys()
    snapshot = [([getattr(row, name) for name in columns], day, protection)
                for row, day, protection in candidates]
    return sha256(json.dumps(snapshot, default=str).encode()).hexdigest()


@router.post("/schedule/generated-delete/preview")
def preview_schedule_deletion(
    data: schemas.ScheduleDeletePreviewRequest,
    _: models.User = Depends(require_admin),
    db: Session = Depends(database.get_db),
):
    candidates = schedule_delete_candidates(db, data)
    protected = sum(protection is not None for _, _, protection in candidates)
    result = {
        "deletable": len(candidates) - protected,
        "protected": protected,
        "total": len(candidates),
        "preview_token": schedule_delete_preview_token(candidates),
    }
    if data.entry_offset is not None:
        group_numbers = dict(db.query(models.Group.id, models.Group.number).all())
        ordered = sorted(candidates, key=lambda item: (
            item[1] or date.max, group_numbers.get(item[0].group_id) or 0, item[0].time_slot or 0,
        ))
        result["entries"] = [
            {"id": row.id, "date": day, "group_number": group_numbers.get(row.group_id),
             "subject_name": row.subject_name, "time_slot": row.time_slot,
             "is_generated": row.is_generated, "protected": protection is not None}
            for row, day, protection in ordered[data.entry_offset:data.entry_offset + 60]
        ]
    return result


@router.post("/schedule/generated-delete")
def delete_generated_schedule(
    data: schemas.GeneratedScheduleDeleteRequest,
    current: models.User = Depends(require_admin),
    db: Session = Depends(database.get_db),
):
    if not verify_password(data.password, current.password_hash):
        raise HTTPException(status_code=401, detail="Неверный пароль текущего аккаунта")
    if not generation_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Дождитесь завершения генерации расписания.")
    try:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().execute(text("BEGIN IMMEDIATE"))
        candidates = schedule_delete_candidates(db, data)
        if data.preview_token is not None and not hmac.compare_digest(
            data.preview_token, schedule_delete_preview_token(candidates)
        ):
            raise HTTPException(status_code=409, detail="Расписание изменилось. Повторите удаление, чтобы проверить актуальный список.")
        if data.entry_ids is not None:
            selected = set(data.entry_ids)
            candidates = [(row, day, protection) for row, day, protection in candidates if row.id in selected]
            if len(candidates) != len(selected) or any(protection for _, _, protection in candidates):
                raise HTTPException(status_code=409, detail="Некоторые выбранные занятия недоступны для удаления. Обновите список.")
        deleted = skipped_archived = skipped_locked = 0
        for row, _, protection in candidates:
            if protection == "archive":
                skipped_archived += 1
            elif protection == "period":
                skipped_locked += 1
            else:
                db.delete(row)
                deleted += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        generation_lock.release()
    return {"ok": True, "deleted": deleted, "skipped_archived": skipped_archived, "skipped_locked": skipped_locked}


@router.get("/schedule/available-options")
def get_schedule_available_options(group_id: int, term_id: int, week_number: int, day_of_week: int, time_slot: int, exclude_entry_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    term = db.query(models.GroupTerm).filter_by(id=term_id, group_id=group_id).first()
    if not term or not 1 <= day_of_week <= 6 or not 1 <= time_slot <= MAX_GRID_SLOTS:
        raise HTTPException(status_code=400, detail="Укажите группу, семестр, день и урок")
    year = db.query(models.AcademicYear).filter_by(id=term.academic_year_id).first()
    if not year:
        raise HTTPException(status_code=400, detail="Учебный год не найден")
    target_date = solver.calendar_date_for_slot(year, week_number, day_of_week - 1)
    group = db.query(models.Group).filter_by(id=group_id).first()
    if (not group or not group_has_classes_on_date(db, group_id, term.academic_year_id, target_date)
            or target_date < term.start_date or target_date > term.end_date
            or (day_of_week == 6 and not group.has_saturday)
            or db.query(models.AcademicDayOff).filter_by(academic_year_id=term.academic_year_id, day_date=target_date).first()
            or db.query(models.GroupBreakDay).filter_by(group_id=group_id, academic_year_id=term.academic_year_id, day_date=target_date).first()):
        return {"plans": [], "teachers": [], "rooms": []}
    entries = schedule_slot_entries(db, term.academic_year_id, week_number, day_of_week, time_slot, exclude_entry_id)
    if any(entry.group_id == group_id for entry in entries):
        return {"plans": [], "teachers": [], "rooms": []}
    teacher_subjects = slot_teacher_subjects(entries)
    curator_teachers = set()
    room_occupancy = {}
    for entry in entries:
        for room_name in entry_room_names(entry):
            if room_name != "Без кабинета":
                room_occupancy[room_name] = room_occupancy.get(room_name, 0) + 1
    hours = db.query(models.CuratorHour).filter(
        models.CuratorHour.is_active.is_(True),
        models.CuratorHour.day_of_week == day_of_week,
        models.CuratorHour.time_slot <= time_slot,
        models.CuratorHour.time_slot + models.CuratorHour.duration > time_slot,
    ).all()
    overrides = {
        (item.group_id, item.curator_hour_id): item
        for item in db.query(models.GroupCuratorHourOverride).filter_by(schedule_date=target_date).all()
    }
    groups = db.query(models.Group).all()
    for hour in hours:
        targets = [group for group in groups if group.id == hour.group_id] if hour.group_id else groups
        for group in targets:
            if not group_has_classes_on_date(db, group.id, term.academic_year_id, target_date):
                continue
            override = overrides.get((group.id, hour.id))
            if override and override.is_hidden:
                continue
            if group.id == group_id:
                return {"plans": [], "teachers": [], "rooms": []}
            teacher_id = override.teacher_id if override and override.teacher_id is not None else (hour.teacher_id or group.curator_teacher_id)
            room = override.room_name if override and override.room_name is not None else (hour.room_name or group.curator_room_name)
            if teacher_id:
                curator_teachers.add(teacher_id)
            if room:
                room_name = room.strip()
                if room_name != "Без кабинета":
                    room_occupancy[room_name] = room_occupancy.get(room_name, 0) + 1
    working_teacher_ids = {
        teacher.id for teacher in db.query(models.Teacher).filter_by(is_active=True).all()
        if teacher.id not in curator_teachers and teacher_works_on_day(teacher, day_of_week)
        and not teacher_is_on_vacation(teacher, week_number)
        and not is_teacher_on_date_vacation(teacher.id, term.academic_year_id, target_date, db)
    }
    teacher_ids = working_teacher_ids - teacher_subjects.keys()
    room_capacities = {
        room.name.strip(): max(1, int(room.max_simultaneous_groups or 1))
        for room in db.query(models.Room).all()
    }
    plans = db.query(models.CoursePlan).filter_by(group_id=group_id, term_id=term_id).all()
    available_plans = []
    overlap_plans = {}
    for plan in plans:
        if supports_automatic_hours(plan):
            assigned_teachers = lesson_teacher_ids(plan)
            has_free_teacher = assigned_teachers <= teacher_ids
            rooms_available = not plan.requires_room or all(
                room_occupancy.get(room, 0) < room_capacities.get(room, 1)
                for room in entry_room_names(plan) if room != "Без кабинета"
            )
            working_assigned = assigned_teachers if assigned_teachers <= working_teacher_ids else set()
        else:
            # For a split workload a slot only needs the teacher chosen for that hour.
            assigned_teachers = {teacher_id for teacher_id, hours in teacher_plan_allocations(plan).items() if hours > 0}
            has_free_teacher = bool(teacher_ids)
            rooms_available = True
            working_assigned = assigned_teachers & working_teacher_ids
        if has_free_teacher and rooms_available:
            available_plans.append(plan.id)
        busy_teachers = working_assigned & teacher_subjects.keys()
        if busy_teachers and all(teacher_subjects[teacher_id] == {plan.subject_name} for teacher_id in busy_teachers):
            overlap_plans[plan.id] = sorted(busy_teachers)
    if exclude_entry_id is not None:
        existing = db.get(models.ScheduleEntry, exclude_entry_id)
        if existing and existing.group_id == group_id and existing.term_id == term_id:
            current_plan = PlanAssignments(plans).for_entry(existing)
            if current_plan and current_plan.id not in available_plans and lesson_teacher_ids(existing) <= teacher_ids:
                available_plans.append(current_plan.id)
    available_rooms = [
        room.name for room in db.query(models.Room).all()
        if room_occupancy.get(room.name.strip(), 0) < max(1, int(room.max_simultaneous_groups or 1))
    ]
    if "Без кабинета" not in available_rooms:
        available_rooms.append("Без кабинета")
    return {"plans": available_plans, "teachers": sorted(teacher_ids), "rooms": available_rooms, "overlap_plans": overlap_plans}


@router.post("/schedule/", response_model=schemas.ScheduleEntryOut)
def create_schedule_entry(entry_data: schemas.ScheduleEntryCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    validate_schedule_entry(entry_data, db)
    assign_schedule_entry_plan(entry_data, db)
    new_entry = models.ScheduleEntry(**entry_data.model_dump())
    db.add(new_entry)
    db.commit()
    db.refresh(new_entry)
    return new_entry


@router.put("/schedule/{entry_id}", response_model=schemas.ScheduleEntryOut)
def update_schedule_entry(entry_id: int, update_data: schemas.ScheduleEntryUpdate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    entry = db.query(models.ScheduleEntry).filter_by(id=entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Занятие не найдено")
    year_id = entry.academic_year_id if entry.academic_year_id is not None else getattr(entry.term, "academic_year_id", None)
    ensure_week_editable(entry.group_id, entry.week_number, year_id, db)
    validate_schedule_entry(update_data, db, exclude_entry_id=entry_id)
    if "plan_id" not in update_data.model_fields_set and plan_scope(entry) == plan_scope(update_data):
        update_data.plan_id = entry.plan_id
    assign_schedule_entry_plan(update_data, db)
    for key, value in update_data.model_dump().items(): setattr(entry, key, value)
    entry.is_generated = False
    db.commit()
    db.refresh(entry)
    return entry


@router.delete("/schedule/{entry_id}")
def delete_schedule_entry(entry_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    entry = db.query(models.ScheduleEntry).filter_by(id=entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Занятие не найдено")
    year_id = entry.academic_year_id if entry.academic_year_id is not None else getattr(entry.term, "academic_year_id", None)
    ensure_week_editable(entry.group_id, entry.week_number, year_id, db)
    db.delete(entry)
    db.commit()
    return {"ok": True}
