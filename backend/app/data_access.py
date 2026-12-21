"""Shared database queries used by API routes and schedule rendering."""

from datetime import date, timedelta
from collections import defaultdict
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import models


def plan_scope(row):
    # A term already identifies its academic year. Year is needed for plans
    # and lessons outside a term, where group and subject can recur each year.
    return row.group_id, row.subject_name, row.term_id, None if row.term_id else row.academic_year_id


def in_academic_year(model, academic_year_id: int):
    """Include older records whose year is recorded on their term only."""
    return in_academic_years(model, (academic_year_id,))


def in_academic_years(model, year_ids):
    term = models.GroupTerm
    terms = select(term.id).where(term.academic_year_id.in_(year_ids))
    return or_(
        model.academic_year_id.in_(year_ids),
        model.academic_year_id.is_(None) & model.term_id.in_(terms),
    )


def entries_in_date_range(db: Session, year: models.AcademicYear, start_date: date, end_date: date):
    entry = models.ScheduleEntry
    monday = year.start_date - timedelta(days=year.start_date.weekday())
    day_offset = (entry.week_number - 1) * 7 + entry.day_of_week - 1
    return db.query(entry).filter(
        in_academic_year(entry, year.id),
        or_(
            entry.schedule_date.between(start_date, end_date),
            entry.schedule_date.is_(None) & day_offset.between((start_date - monday).days, (end_date - monday).days),
        ),
    )


def schedule_entry_date(entry: models.ScheduleEntry, year: models.AcademicYear | None) -> date | None:
    if entry.schedule_date is not None:
        return entry.schedule_date
    if year is None or not entry.week_number or not entry.day_of_week:
        return None
    monday = year.start_date - timedelta(days=year.start_date.weekday())
    return monday + timedelta(weeks=entry.week_number - 1, days=entry.day_of_week - 1)


def teacher_plan_allocations(plan: models.CoursePlan) -> dict[int, int | None]:
    assigned = {plan.teacher2_id: plan.teacher2_hours, plan.teacher_id: plan.teacher_hours}
    if plan.teacher_id == plan.teacher2_id and plan.teacher_hours is None:
        assigned[plan.teacher_id] = plan.teacher2_hours
    return {teacher: plan.total_hours if hours is None else hours for teacher, hours in assigned.items()
            if teacher is not None}


class PlanAssignments:
    def __init__(self, plans):
        self.by_scope = defaultdict(list)
        for plan in plans:
            self.by_scope[plan_scope(plan)].append(plan)

    def for_entry(self, entry):
        candidates = self.by_scope.get(plan_scope(entry), ())
        if entry.plan_id is not None:
            return next((plan for plan in candidates if plan.id == entry.plan_id), None)
        if len(candidates) == 1:
            return candidates[0]
        teachers = {entry.teacher_id, entry.teacher2_id} - {None}
        matches = [plan for plan in candidates
                   if teachers and teachers == {plan.teacher_id, plan.teacher2_id} - {None}]
        return matches[0] if len(matches) == 1 else None


def schedule_entries_for_plans(db: Session, plans):
    entry = models.ScheduleEntry
    term_ids = {plan.term_id for plan in plans}
    terms = entry.term_id.in_(term_ids - {None})
    if None in term_ids:
        terms = or_(terms, entry.term_id.is_(None))
    return db.query(entry).filter(terms, entry.group_id.in_({plan.group_id for plan in plans}))


def common_curator_hour_filter():
    """Support legacy zero and the nullable representation of a common hour."""
    return or_(models.CuratorHour.group_id == 0, models.CuratorHour.group_id.is_(None))


def remove_entries_for_dates(
    db: Session,
    academic_year_id: int,
    start_date: date,
    end_date: date,
    teacher_id: Optional[int] = None,
    group_id: Optional[int] = None,
) -> int:
    year = db.get(models.AcademicYear, academic_year_id)
    if year is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    query = entries_in_date_range(db, year, start_date, end_date)
    if teacher_id is not None:
        query = query.filter(or_(models.ScheduleEntry.teacher_id == teacher_id, models.ScheduleEntry.teacher2_id == teacher_id))
    if group_id is not None:
        query = query.filter(models.ScheduleEntry.group_id == group_id)
    if query.first():
        raise HTTPException(status_code=409, detail="На выбранные даты уже назначены занятия. Сначала перенесите или удалите их в расписании.")
    if teacher_id is None:
        monday = year.start_date - timedelta(days=year.start_date.weekday())
        first_week = max(1, (start_date - monday).days // 7 + 1)
        last_week = max(1, (end_date - monday).days // 7 + 1)
        locked = db.query(models.ArchivedWeek).filter(
            models.ArchivedWeek.academic_year_id == academic_year_id,
            models.ArchivedWeek.week_number.between(first_week, last_week),
            models.ArchivedWeek.is_archived.is_(True),
        )
        if group_id is not None:
            locked = locked.filter_by(group_id=group_id)
        if locked.first():
            raise HTTPException(status_code=423, detail="Выбранная дата относится к заблокированной неделе")
    return 0


def group_has_classes_on_date(db: Session, group_id: int, academic_year_id: Optional[int], target_date: Optional[date]) -> bool:
    """Whether an implicit common hour may exist for this group on this date."""
    if target_date is None:
        return True
    if academic_year_id is None:
        year = db.query(models.AcademicYear).filter_by(is_active=True).first()
        academic_year_id = year.id if year else None
    if academic_year_id is None:
        return False
    in_term = db.query(models.GroupTerm.id).filter(
        models.GroupTerm.group_id == group_id,
        models.GroupTerm.academic_year_id == academic_year_id,
        models.GroupTerm.is_active.is_(True),
        models.GroupTerm.start_date <= target_date,
        models.GroupTerm.end_date >= target_date,
    ).first()
    if not in_term:
        return False
    if db.query(models.AcademicDayOff.id).filter_by(
        academic_year_id=academic_year_id, day_date=target_date
    ).first():
        return False
    return not db.query(models.GroupBreakDay.id).filter_by(
        academic_year_id=academic_year_id, group_id=group_id, day_date=target_date
    ).first()
