from collections import Counter, defaultdict
from datetime import timedelta

from sqlalchemy import or_

from .. import models


WEEK = timedelta(weeks=1)
DAY = timedelta(days=1)


def monday(day):
    return day - timedelta(days=day.weekday())


def teaching_weeks(term, year, group, days_off):
    """Count teaching days in each calendar week, including partial weeks."""
    planned_start = monday(year.start_date) + (term.start_week - 1) * WEEK
    start = term.start_date or max(year.start_date, planned_start)
    end = term.end_date or (planned_start + max(1, term.weeks) * WEEK - DAY)
    last_weekday = 5 if group.has_saturday else 4
    counts = Counter()
    day = start
    while day <= end:
        if day.weekday() <= last_weekday and day not in days_off:
            counts[monday(day)] += 1
        day += DAY
    return counts


def summarize_workload(db, year, term_number, include_unscoped_legacy):
    teachers = db.query(models.Teacher).all()
    rooms = {room.id: room.name for room in db.query(models.Room)}
    assigned = defaultdict(list)

    if year is not None:
        term_query = db.query(models.GroupTerm, models.Group).join(models.Group).filter(
            models.GroupTerm.academic_year_id == year.id,
        )
        if term_number is not None:
            term_query = term_query.filter(models.GroupTerm.term_number == term_number)
        holidays = {row.day_date for row in db.query(models.AcademicDayOff).filter_by(academic_year_id=year.id)}
        group_breaks = defaultdict(set)
        for row in db.query(models.GroupBreakDay).filter_by(academic_year_id=year.id):
            group_breaks[row.group_id].add(row.day_date)

        terms = {}
        first_terms = defaultdict(list)
        for term, group in term_query:
            terms[term.id] = (group.id, teaching_weeks(term, year, group, holidays | group_breaks[group.id]))
            if term.term_number == 1:
                first_terms[group.id].append(term.id)

        plan_year = models.CoursePlan.academic_year_id == year.id
        if include_unscoped_legacy:
            plan_year = or_(plan_year, models.CoursePlan.academic_year_id.is_(None))
        plan_query = db.query(models.CoursePlan).filter(or_(
            models.CoursePlan.term_id.in_(terms),
            models.CoursePlan.term_id.is_(None) & plan_year,
        ))
        for plan in plan_query:
            term_id = plan.term_id
            if term_id is None:
                candidates = first_terms.get(plan.group_id, [])
                if len(candidates) != 1:
                    continue
                term_id = candidates[0]
            group_id, weeks = terms[term_id]
            if group_id != plan.group_id:
                continue
            subject = (plan.subject_name or "").strip()
            allocations = {plan.teacher2_id: plan.teacher2_hours, plan.teacher_id: plan.teacher_hours}
            if plan.teacher_id == plan.teacher2_id and plan.teacher_hours is None:
                allocations[plan.teacher_id] = plan.teacher2_hours
            for teacher_id, hours in allocations.items():
                if teacher_id is not None:
                    assigned[teacher_id].append((subject, plan.total_hours if hours is None else hours,
                                                plan.max_weekly_hours or 0, weeks))

    result = []
    for teacher in teachers:
        total_hours = Counter()
        hours_by_week = Counter()
        subject_by_week = defaultdict(Counter)
        limits_by_week = defaultdict(Counter)
        for subject, hours, plan_limit, weeks in assigned[teacher.id]:
            if not hours or hours <= 0:
                continue
            total_hours[subject] += hours
            teaching_days = sum(weeks.values())
            for week, days in weeks.items():
                estimated = hours * days / teaching_days
                hours_by_week[week] += estimated
                subject_by_week[week][subject] += estimated
                limits_by_week[week][subject] += plan_limit

        peak = max(sorted(hours_by_week), key=hours_by_week.get, default=None)
        result.append({
            "id": teacher.id,
            "name": teacher.name,
            "room_name": rooms.get(teacher.room_id, "Без кабинета"),
            "max_hours_per_week": teacher.max_hours_per_week,
            "assigned_weekly_hours": round(hours_by_week[peak], 1),
            "peak_week_start": peak,
            "total_semester_hours": sum(total_hours.values()),
            "subject_loads": [
                {
                    "subject_name": subject,
                    "weekly_hours": round(subject_by_week[peak][subject], 1),
                    "plan_limit": limits_by_week[peak][subject],
                    "total_hours": total_hours[subject],
                }
                for subject in sorted(total_hours, key=str.casefold)
            ],
        })
    return result
