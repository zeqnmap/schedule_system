"""Academic calendar calculations and protections shared by routes."""

from datetime import date, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from .. import models, solver

def calendar_week_for_date(year_start: date, target: date) -> int:
    """Return the Monday-based timetable week containing target."""
    year_monday = year_start - timedelta(days=year_start.isoweekday() - 1)
    return max(1, ((target - year_monday).days // 7) + 1)


def ensure_lessons_fit_calendar(lessons, year, start_date: date, end_date: date, scope: str) -> None:
    for lesson in lessons.yield_per(500):
        lesson_date = lesson.schedule_date
        if lesson_date is None and lesson.week_number and lesson.day_of_week:
            lesson_date = solver.calendar_date_for_slot(year, lesson.week_number, lesson.day_of_week - 1)
        if lesson_date is None:
            raise HTTPException(status_code=409, detail=f"Не удалось определить дату занятия №{lesson.id}. Проверьте расписание перед изменением дат.")
        if not start_date <= lesson_date <= end_date:
            group = lesson.group.number if lesson.group else lesson.group_id
            raise HTTPException(
                status_code=409,
                detail=f"Занятие №{lesson.id} группы {group} от {lesson_date:%d.%m.%Y} окажется за пределами {scope}.",
            )


def ensure_week_editable(group_id: int, week_number: int, academic_year_id: Optional[int], db: Session):
    if academic_year_id is None:
        raise HTTPException(status_code=400, detail="Для изменения расписания укажите учебный год")
    record = db.query(models.ArchivedWeek).filter_by(
        group_id=group_id, week_number=week_number, academic_year_id=academic_year_id, is_archived=True
    ).first()
    if record and record.is_archived:
        raise HTTPException(status_code=423, detail="Эта неделя заблокирована для изменений")
