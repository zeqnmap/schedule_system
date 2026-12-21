"""Read-only semester timetable shared by the browser and the PDF."""

from collections import defaultdict
from datetime import timedelta
from typing import Literal, NamedTuple

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import joinedload

from .. import models
from ..data_access import entries_in_date_range, schedule_entry_date
from .schedule_validation import entry_room_names

Level = Literal["sso", "pto"]
LEVEL_NAMES = {"sso": "ССО", "pto": "ПТО"}
DAY_NAMES = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")


class Lesson(NamedTuple):
    slot: int
    subject: str
    room: str
    teacher: str
    plan_id: int | None
    teacher_ids: tuple

    def display(self):
        return dict(slot=self.slot, subject=self.subject, room=self.room, teacher=self.teacher)


def lessons_by_slot(lessons):
    by_slot = defaultdict(list)
    for lesson in lessons:
        by_slot[lesson.slot].append(lesson)
    return by_slot


def term_groups(db, year_id):
    terms = db.query(models.GroupTerm).options(joinedload(models.GroupTerm.group)).filter_by(
        academic_year_id=year_id,
    ).filter(models.GroupTerm.start_date.isnot(None), models.GroupTerm.end_date.isnot(None))
    return sorted(terms, key=lambda term: (term.term_number, term.group.number, term.start_date, term.id))


def curator_lessons(db, teachers, group_ids, start, end):
    hour = models.CuratorHour
    hours = db.query(hour).filter(
        hour.is_active.is_(True),
        or_(hour.group_id.in_(group_ids), hour.group_id.is_(None), hour.group_id == 0),
    ).order_by(hour.id).all()
    common, specific = defaultdict(list), defaultdict(list)
    for item in hours:
        if item.group_id:
            specific[item.group_id, item.day_of_week - 1].append(item)
        else:
            common[item.day_of_week - 1].append(item)
    override = models.GroupCuratorHourOverride
    overrides = {
        (item.group_id, item.curator_hour_id, item.schedule_date): item
        for item in db.query(override).filter(override.group_id.in_(group_ids), override.schedule_date.between(start, end))
    }

    def for_date(group, day):
        custom = specific[group.id, day.weekday()]
        custom_slots = {item.time_slot for item in custom}
        for item in custom + [item for item in common[day.weekday()] if item.time_slot not in custom_slots]:
            change = overrides.get((group.id, item.id, day))
            if change and change.is_hidden:
                continue
            teacher = change.teacher_id if change and change.teacher_id is not None else item.teacher_id or group.curator_teacher_id
            room = change.room_name if change and change.room_name is not None else item.room_name or group.curator_room_name
            subject = "Информационный час" if item.hour_type == "information" else "Кураторский час"
            for slot in range(item.time_slot, item.time_slot + item.duration):
                yield Lesson(slot, subject, room or "", teachers.get(teacher, ""), None, (teacher,))

    return for_date


def build_semester_schedules(db, year, level, start, end, group_numbers, practice_days, *, allow_empty=False):
    if not year.start_date <= start <= end <= year.end_date:
        raise HTTPException(422, "Выберите даты внутри учебного года в правильном порядке")
    selected = set(group_numbers)
    by_term = defaultdict(list)
    for term in term_groups(db, year.id):
        if term.group.number in selected and term.start_date <= end and term.end_date >= start:
            by_term[term.term_number].append(term)
    if not by_term and not allow_empty:
        raise HTTPException(404, "У выбранных групп нет занятий по календарю в этом диапазоне")
    reports = [
        build_semester_schedule(db, year, number, level, terms, start, end, group_numbers, practice_days)
        for number, terms in by_term.items()
    ]
    reports = [report for report in reports if report["days"]]
    if not reports and not allow_empty:
        raise HTTPException(404, "В выбранном диапазоне нет учебных дней")
    return reports


def build_semester_schedule(db, year, term_number, level, terms, start, end, group_numbers, practice_days):
    present = {term.group.number for term in terms}
    numbers = [number for number in dict.fromkeys(group_numbers) if number in present]
    dates_by_group = defaultdict(set)
    groups = {}
    for term in terms:
        group = term.group
        groups[group.id] = group
        first, last = max(start, term.start_date), min(end, term.end_date)
        dates_by_group[group.id].update(
            first + timedelta(days=offset)
            for offset in range((last - first).days + 1)
        )
    groups_by_number = {group.number: group for group in groups.values()}
    start = min(min(dates) for dates in dates_by_group.values())
    end = max(max(dates) for dates in dates_by_group.values())
    term_ids = {term.id for term in terms}
    entry = models.ScheduleEntry
    teachers = dict(db.query(models.Teacher.id, models.Teacher.name).all())
    entries = defaultdict(list)
    for row in entries_in_date_range(db, year, start, end).filter(
        entry.group_id.in_(groups), or_(entry.term_id.in_(term_ids), entry.term_id.is_(None)),
    ).order_by(entry.time_slot, entry.id):
        day = schedule_entry_date(row, year)
        if day not in dates_by_group[row.group_id]:
            continue
        teacher_ids = tuple(teacher for teacher in (row.teacher_id, row.teacher2_id) if teacher is not None)
        entries[row.group_id, day].append(Lesson(
            row.time_slot, row.subject_name or "", " / ".join(entry_room_names(row)),
            " / ".join(teachers[teacher] for teacher in teacher_ids if teacher in teachers),
            row.plan_id, teacher_ids,
        ))

    holidays = dict(db.query(models.AcademicDayOff.day_date, models.AcademicDayOff.title).filter_by(academic_year_id=year.id))
    breaks = {
        (item.group_id, item.day_date): item.title or "Перерыв в занятиях"
        for item in db.query(models.GroupBreakDay).filter_by(academic_year_id=year.id)
        .filter(models.GroupBreakDay.group_id.in_(groups))
    }
    implicit_lessons = curator_lessons(db, teachers, groups, start, end)
    weekdays = {day.weekday() for _, day in entries}
    weekdays.update(
        day.weekday() for group_id, dates in dates_by_group.items() for day in dates
        if day.weekday() in practice_days.get(groups[group_id].number, ())
    )
    weekdays.update(
        day.weekday() for group_id, dates in dates_by_group.items() for day in dates
        if day.weekday() < 5 or (day.weekday() == 5 and groups[group_id].has_saturday)
    )

    result = dict(year=year.name, term=term_number, level=LEVEL_NAMES[level], start=start, end=end,
                  groups=numbers, periods={
                      number: (min(dates_by_group[group.id]), max(dates_by_group[group.id]))
                      for number, group in groups_by_number.items()
                  }, practice={number: len(practice_days.get(number, ())) for number in numbers},
                  days=[], changes=[])
    for weekday in sorted(weekdays):
        cells = []
        for number in numbers:
            group = groups_by_number[number]
            group_days = sorted(day for day in dates_by_group[group.id] if day.weekday() == weekday)
            is_practice = bool(group_days) and weekday in practice_days.get(number, ())
            patterns = defaultdict(list)
            teaching_patterns = set()
            for day in group_days:
                actual = entries[group.id, day]
                if weekday >= 5 and not actual and not is_practice and not (weekday == 5 and group.has_saturday):
                    continue
                status = ""
                scheduled = bool(actual)
                if day in holidays:
                    status = holidays[day] or "Выходной"
                elif (group.id, day) in breaks:
                    status = breaks[group.id, day]
                elif not is_practice:
                    actual = sorted([*actual, *implicit_lessons(group, day)], key=lambda lesson: lesson.slot)
                pattern = status, tuple(actual)
                patterns[pattern].append(day)
                if scheduled and not status:
                    teaching_patterns.add(pattern)

            # Days with explicit lessons define the teaching pattern if there are any.
            # Equal counts favor the earliest occurrence.
            eligible = [pattern for pattern in patterns if not pattern[0]
                        and (not teaching_patterns or pattern in teaching_patterns)]
            baseline = ("", ()) if is_practice else max(eligible, key=lambda pattern: len(patterns[pattern]), default=("", ()))
            cells.append(dict(practice=is_practice, lessons=[lesson.display() for lesson in baseline[1]]))
            baseline_slots = lessons_by_slot(baseline[1])
            for (status, lessons), dates in patterns.items():
                if (status, lessons) == baseline:
                    continue
                label = status or ("ПО · уроки в базе" if is_practice else "")
                actual_slots = lessons_by_slot(lessons)
                if status:
                    updated = lessons
                    cancelled = []
                else:
                    updated = [lesson for slot, items in actual_slots.items()
                               if items != baseline_slots.get(slot) for lesson in items]
                    cancelled = sorted(baseline_slots.keys() - actual_slots.keys())
                result["changes"].append(dict(
                    group=number, day=DAY_NAMES[weekday], dates=dates, status=label,
                    lessons=[lesson.display() for lesson in updated], cancelled=cancelled,
                ))
        slots = max(1, max((lesson["slot"] for cell in cells for lesson in cell["lessons"]), default=0))
        result["days"].append(dict(name=DAY_NAMES[weekday], slots=slots, cells=cells))
    result["changes"].sort(key=lambda change: (change["dates"][0], numbers.index(change["group"])))
    return result
