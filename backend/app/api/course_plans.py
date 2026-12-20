"""Subject catalog, course plans, and progress reporting."""

from collections import Counter, defaultdict
from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import database, models, schemas, solver
from ..data_access import in_academic_year, plan_scope, PlanAssignments, schedule_entries_for_plans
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


@router.post("/course_plans/", response_model=schemas.CoursePlanOut)
def create_course_plan(plan: schemas.CoursePlanCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    normalize_plan_rooms(plan)
    if plan.term_id:
        term = db.query(models.GroupTerm).filter_by(id=plan.term_id, group_id=plan.group_id).first()
        if not term:
            raise HTTPException(status_code=400, detail="Выбранный семестр не принадлежит этой группе")
        plan.academic_year_id = term.academic_year_id
    db_plan = models.CoursePlan(**plan.model_dump())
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
    if plan_scope(plan) != plan_scope(plan_data) and db.query(models.ScheduleEntry).filter_by(plan_id=plan_id).first():
        raise HTTPException(status_code=409, detail="Сначала переназначьте занятия, связанные с этим учебным планом")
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
    if db.query(models.ScheduleEntry).filter_by(plan_id=plan_id).first():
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
    for entry in schedule_entries_for_plans(db, plans).yield_per(500):
        plan = assignments.for_entry(entry)
        if plan is not None:
            entries_by_plan[plan.id].append(entry)
        elif len(assignments.by_scope.get(plan_scope(entry), ())) > 1:
            ambiguous_hours[plan_scope(entry)] += 1
    groups_dict = {g.id: g.number for g in db.query(models.Group).all()}
    teachers_dict = {t.id: t.name for t in db.query(models.Teacher).all()}
    years = {year.id: year for year in db.query(models.AcademicYear).all()}

    result = []
    for p in plans:
        entries = entries_by_plan[p.id]
        actual_count = len(entries)
        completed_count = future_count = undated_count = 0
        for entry in entries:
            entry_date = entry.schedule_date
            year = years.get(entry.academic_year_id or p.academic_year_id or academic_year_id)
            if entry_date is None and year and entry.week_number and entry.day_of_week:
                entry_date = solver.calendar_date_for_slot(year, entry.week_number, entry.day_of_week - 1)
            if entry_date is None:
                undated_count += 1
            elif entry_date <= as_of:
                completed_count += 1
            else:
                future_count += 1

        percentage = round((actual_count / p.total_hours * 100), 1) if p.total_hours > 0 else 0
        term = db.query(models.GroupTerm).filter_by(id=p.term_id).first() if p.term_id else None
        result.append({
            "plan_id": p.id, "group_id": p.group_id, "group_number": groups_dict.get(p.group_id, str(p.group_id)),
            "subject_name": p.subject_name,
            "teacher_name": teachers_dict.get(p.teacher_id) or teachers_dict.get(p.teacher2_id, "Не назначен"),
            "teacher2_name": (
                teachers_dict.get(p.teacher2_id)
                if p.teacher_id and p.teacher2_id and p.teacher2_id != p.teacher_id
                else None
            ),
            "total_hours": p.total_hours, "scheduled_hours": actual_count, "diff": actual_count - p.total_hours,
            "completed_hours": completed_count, "future_hours": future_count, "undated_hours": undated_count,
            "ambiguous_hours": ambiguous_hours[plan_scope(p)],
            "percentage": min(percentage, 100.0), "raw_percentage": percentage,
            "term_id": p.term_id, "term_name": term.name if term else "Семестр не указан"
        })
    return result
