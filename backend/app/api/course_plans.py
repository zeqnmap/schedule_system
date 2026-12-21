"""Subject catalog, course plans, and progress reporting."""

from collections import Counter, defaultdict
from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import database, models, schemas
from ..course_hours import group_plan_hours, lesson_teacher_ids, teacher_plan_allocations, unassigned_plan_hours
from ..data_access import PlanAssignments, in_academic_year, plan_scope, schedule_entries_for_plans, schedule_entry_date
from ..security import require_admin
from ..services.year_catalog import ensure_no_catalog_links, year_resource_ids

router = APIRouter()


@router.get("/subjects/", response_model=List[schemas.SubjectOut])
def get_subjects(academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    subject = models.Subject
    query = db.query(subject)
    if academic_year_id is not None:
        query = query.filter(subject.id.in_(year_resource_ids("subjects", academic_year_id)))
    return query.order_by(subject.id).all()


@router.post("/subjects/", response_model=schemas.SubjectOut)
def create_subject(subj: schemas.SubjectCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db_subj = models.Subject(name=subj.name)
    db.add(db_subj)
    db.commit()
    db.refresh(db_subj)
    return db_subj


@router.delete("/subjects/{subject_id}")
def delete_subject(subject_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    subject = db.get(models.Subject, subject_id)
    if subject is None:
        raise HTTPException(status_code=404, detail="Дисциплина не найдена")
    ensure_no_catalog_links(db, "subjects", subject_id)
    if any(db.query(model.id).filter_by(subject_name=subject.name).first()
           for model in (models.CoursePlan, models.ScheduleEntry, models.AlgorithmRule)):
        raise HTTPException(status_code=409, detail="Дисциплина используется в планах, расписании или правилах")
    db.delete(subject)
    db.commit()
    return {"ok": True}


def normalize_plan_rooms(plan):
    plan.room_name = (plan.room_name or "").strip() or None
    plan.room2_name = (plan.room2_name or "").strip() or None
    if not plan.requires_room:
        plan.room_name = None
        plan.room2_name = None
        return
    if plan.room_name and plan.room_name == plan.room2_name:
        raise HTTPException(status_code=400, detail="Выберите разные кабинеты для дисциплины")


def normalize_plan_hours(plan, previous=None):
    if plan.total_hours < 0:
        raise HTTPException(status_code=400, detail="Часы группы не могут быть отрицательными")
    if plan.teacher_id is not None and plan.teacher_id == plan.teacher2_id:
        raise HTTPException(status_code=400, detail="Выберите разных преподавателей")
    if plan.teacher_id is None and plan.teacher2_id is not None:
        plan.teacher_id, plan.teacher2_id = plan.teacher2_id, None

    if plan.teacher2_id is None:
        # Keep an Excel vacancy only while its original assignment is retained.
        vacancy = (previous is not None and previous.teacher_id == plan.teacher_id
                   and unassigned_plan_hours(previous))
        if vacancy:
            if "auto_schedule" not in plan.model_fields_set:
                plan.auto_schedule = False
            if plan.auto_schedule:
                raise HTTPException(status_code=400, detail="Назначьте преподавателя на часы вакансии перед автогенерацией")
            plan.teacher2_hours = vacancy
            if "teacher_hours" not in plan.model_fields_set:
                plan.teacher_hours = previous.teacher_hours
        else:
            plan.teacher_hours = plan.total_hours if plan.teacher_id is not None else None
            plan.teacher2_hours = None
    elif previous is not None:
        for teacher_field, hours_field in (("teacher_id", "teacher_hours"), ("teacher2_id", "teacher2_hours")):
            if hours_field not in plan.model_fields_set and getattr(plan, teacher_field) == getattr(previous, teacher_field):
                # The single-teacher value was derived, so it remains a default when adding a second teacher.
                if previous.teacher2_id is not None or unassigned_plan_hours(previous):
                    setattr(plan, hours_field, getattr(previous, hours_field))

    for hours in (plan.teacher_hours, plan.teacher2_hours if plan.teacher2_id is not None else None):
        if hours is not None and not 0 <= hours <= plan.total_hours:
            raise HTTPException(status_code=400, detail="Нагрузка преподавателя должна быть от 0 до числа часов группы")


def plan_has_lessons(db, plan):
    entry = models.ScheduleEntry
    if db.query(entry.id).filter_by(plan_id=plan.id).first():
        return True
    candidates = db.query(models.CoursePlan).filter_by(
        group_id=plan.group_id, subject_name=plan.subject_name, term_id=plan.term_id,
    ).all()
    assignments = PlanAssignments(candidates)
    return any(assignments.for_entry(row) is plan for row in
               schedule_entries_for_plans(db, [plan]).filter(entry.plan_id.is_(None)))


def ensure_legacy_attribution(db, previous, updated):
    candidates = db.query(models.CoursePlan).filter_by(
        group_id=updated.group_id, subject_name=updated.subject_name, term_id=updated.term_id,
    ).all()
    scope = plan_scope(updated)
    candidates = [candidate for candidate in candidates if plan_scope(candidate) == scope]
    if not any(candidate is not previous for candidate in candidates):
        return
    before = PlanAssignments(candidates)
    after = PlanAssignments([candidate for candidate in candidates if candidate is not previous] + [updated])
    lessons = schedule_entries_for_plans(db, [updated]).filter(models.ScheduleEntry.plan_id.is_(None))
    for lesson in lessons:
        prior_plan = before.for_entry(lesson)
        new_plan = after.for_entry(lesson)
        if prior_plan is not None and new_plan is not prior_plan and not (prior_plan is previous and new_plan is updated):
            raise HTTPException(status_code=409, detail="Сначала укажите учебный план в ранее сохранённых занятиях")


@router.post("/course_plans/", response_model=schemas.CoursePlanOut)
def create_course_plan(plan: schemas.CoursePlanCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    normalize_plan_rooms(plan)
    normalize_plan_hours(plan)
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    if plan.term_id:
        term = db.query(models.GroupTerm).filter_by(id=plan.term_id, group_id=plan.group_id).first()
        if not term:
            raise HTTPException(status_code=400, detail="Выбранный семестр не принадлежит этой группе")
        plan.academic_year_id = term.academic_year_id
    db_plan = models.CoursePlan(**plan.model_dump())
    ensure_legacy_attribution(db, None, db_plan)
    db.add(db_plan)
    db.commit()
    db.refresh(db_plan)
    return db_plan


@router.get("/course_plans/", response_model=List[schemas.CoursePlanOut])
def read_course_plans(skip: int = 0, limit: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    query = db.query(models.CoursePlan)
    if academic_year_id is not None: query = query.filter(in_academic_year(models.CoursePlan, academic_year_id))
    return query.order_by(models.CoursePlan.id).offset(skip).limit(limit).all()


@router.put("/course_plans/{plan_id}", response_model=schemas.CoursePlanOut)
def update_course_plan(plan_id: int, plan_data: schemas.CoursePlanCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    normalize_plan_rooms(plan_data)
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    plan = db.get(models.CoursePlan, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="Учебный план не найден")
    if plan_data.term_id:
        term = db.query(models.GroupTerm).filter_by(id=plan_data.term_id, group_id=plan_data.group_id).first()
        if term is None:
            raise HTTPException(status_code=400, detail="Выбранный семестр не принадлежит этой группе")
        plan_data.academic_year_id = term.academic_year_id
    elif "academic_year_id" not in plan_data.model_fields_set and not plan.term_id:
        plan_data.academic_year_id = plan.academic_year_id
    normalize_plan_hours(plan_data, plan)
    if plan_scope(plan) != plan_scope(plan_data) and plan_has_lessons(db, plan):
        raise HTTPException(status_code=409, detail="Сначала переназначьте занятия, связанные с этим учебным планом")
    if plan_scope(plan) != plan_scope(plan_data) or lesson_teacher_ids(plan) != lesson_teacher_ids(plan_data):
        ensure_legacy_attribution(db, plan, plan_data)
    plan.subject_name = plan_data.subject_name
    plan.total_hours = plan_data.total_hours
    plan.max_weekly_hours = plan_data.max_weekly_hours
    plan.group_id = plan_data.group_id
    plan.teacher_id = plan_data.teacher_id
    plan.teacher2_id = plan_data.teacher2_id
    plan.teacher_hours = plan_data.teacher_hours
    plan.teacher2_hours = plan_data.teacher2_hours
    plan.room_name = plan_data.room_name
    plan.room2_name = plan_data.room2_name
    plan.auto_schedule = plan_data.auto_schedule
    plan.requires_room = plan_data.requires_room
    plan.term_id = plan_data.term_id
    plan.academic_year_id = plan_data.academic_year_id
    db.commit()
    db.refresh(plan)
    return plan


@router.delete("/course_plans/{plan_id}")
def delete_course_plan(plan_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().execute(text("BEGIN IMMEDIATE"))
    plan = db.get(models.CoursePlan, plan_id)
    if plan is not None and plan_has_lessons(db, plan):
        raise HTTPException(status_code=409, detail="Сначала переназначьте занятия, связанные с этим учебным планом")
    db.query(models.CoursePlan).filter(models.CoursePlan.id == plan_id).delete()
    db.commit()
    return {"ok": True}


@router.get("/plans-progress/")
def get_plans_progress(group_id: Optional[int] = None, academic_year_id: Optional[int] = None, term_id: Optional[int] = None, as_of: Optional[date] = None, db: Session = Depends(database.get_db)):
    as_of = as_of or date.today()
    query = db.query(models.CoursePlan)
    if group_id: query = query.filter(models.CoursePlan.group_id == group_id)
    if term_id: query = query.filter(models.CoursePlan.term_id == term_id)
    if academic_year_id is not None:
        query = query.filter(in_academic_year(models.CoursePlan, academic_year_id))
    plans = query.all()
    assignments = PlanAssignments(plans)
    entries_by_plan = defaultdict(list)
    ambiguous_hours = Counter()
    entry_query = schedule_entries_for_plans(db, plans)
    if academic_year_id is not None:
        entry_query = entry_query.filter(in_academic_year(models.ScheduleEntry, academic_year_id))
    for entry in entry_query.yield_per(500):
        plan = assignments.for_entry(entry)
        if plan is not None:
            entries_by_plan[plan.id].append(entry)
        elif len(assignments.by_scope.get(plan_scope(entry), ())) > 1:
            ambiguous_hours[plan_scope(entry)] += 1
    groups_dict = {g.id: g.number for g in db.query(models.Group).all()}
    teachers_dict = {t.id: t.name for t in db.query(models.Teacher).all()}
    years = {year.id: year for year in db.query(models.AcademicYear).all()}

    terms = {term.id: term for term in db.query(models.GroupTerm).filter(
        models.GroupTerm.id.in_({plan.term_id for plan in plans if plan.term_id is not None})
    )}
    result = []
    for p in plans:
        entries = entries_by_plan[p.id]
        actual_count = len(entries)
        completed_count = future_count = undated_count = 0
        term = terms.get(p.term_id)
        planned_by_teacher = teacher_plan_allocations(p)
        scheduled_by_teacher = Counter()
        for entry in entries:
            scheduled_by_teacher.update(lesson_teacher_ids(entry))
            year = years.get(entry.academic_year_id or (term.academic_year_id if term else p.academic_year_id))
            entry_date = schedule_entry_date(entry, year)
            if entry_date is None:
                undated_count += 1
            elif entry_date <= as_of:
                completed_count += 1
            else:
                future_count += 1

        total_hours = group_plan_hours(p)
        percentage = round(actual_count / total_hours * 100, 1) if total_hours else 0
        teacher_workload = [
            {"teacher_id": teacher_id, "teacher_name": teachers_dict.get(teacher_id, str(teacher_id)),
             "planned_hours": planned_by_teacher.get(teacher_id, 0), "scheduled_hours": scheduled_by_teacher[teacher_id]}
            for teacher_id in dict.fromkeys([*planned_by_teacher, *sorted(scheduled_by_teacher)])
        ]
        result.append({
            "plan_id": p.id, "group_id": p.group_id, "group_number": groups_dict.get(p.group_id, str(p.group_id)),
            "subject_name": p.subject_name,
            "teacher_name": teachers_dict.get(p.teacher_id) or teachers_dict.get(p.teacher2_id, "Не назначен"),
            "teacher2_name": (
                teachers_dict.get(p.teacher2_id)
                if p.teacher_id and p.teacher2_id and p.teacher2_id != p.teacher_id
                else None
            ),
            "total_hours": total_hours, "scheduled_hours": actual_count, "diff": actual_count - total_hours,
            "teacher_workload": teacher_workload, "unassigned_plan_hours": unassigned_plan_hours(p),
            "teacher_workload_matches": bool(teacher_workload or not total_hours) and all(
                row["planned_hours"] == row["scheduled_hours"] for row in teacher_workload
            ),
            "completed_hours": completed_count, "future_hours": future_count, "undated_hours": undated_count,
            "ambiguous_hours": ambiguous_hours[plan_scope(p)],
            "percentage": min(percentage, 100.0), "raw_percentage": percentage,
            "term_id": p.term_id, "term_name": term.name if term else "Семестр не указан"
        })
    return result
