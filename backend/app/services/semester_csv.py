"""Read a timetable CSV into a private, in-memory report dataset."""

import csv
from contextlib import contextmanager
from datetime import date
from io import StringIO

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from .. import models
from ..data_access import entries_in_date_range, schedule_entry_date
from .semester_schedule import term_groups
from .schedule_validation import entry_room_names

FIELDS = {"date", "group", "slot", "subject", "teacher", "room"}


@contextmanager
def csv_timetable(content):
    stream = StringIO(content.lstrip("\ufeff"), newline="")
    try:
        dialect = csv.Sniffer().sniff(stream.readline(), delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    stream.seek(0)
    reader = csv.DictReader(stream, dialect=dialect)
    if not FIELDS.issubset(reader.fieldnames or ()):
        raise HTTPException(422, "Колонки CSV: date, group, slot, subject, teacher, room")
    lessons = []
    for line, row in enumerate(reader, 2):
        try:
            day = date.fromisoformat(row["date"].strip())
            group, slot = int(row["group"]), int(row["slot"])
            subject, teacher, room = (row[key].strip() for key in ("subject", "teacher", "room"))
            if not (0 < group < 2**53 and 0 < slot <= 30 and 0 < len(subject) <= 300
                    and len(teacher) <= 200 and len(room) <= 120):
                raise ValueError
        except (ValueError, AttributeError):
            raise HTTPException(422, f"Проверьте строку CSV {line}: дата ГГГГ-ММ-ДД, номер группы, урок 1–30 и предмет") from None
        lessons.append((day, group, slot, subject, teacher, room))
    if not lessons:
        raise HTTPException(422, "В CSV нет занятий")
    first = min(lesson[0] for lesson in lessons)
    last = max(lesson[0] for lesson in lessons)
    if (last - first).days > 370:
        raise HTTPException(422, "Один CSV должен содержать расписание в пределах одного учебного года")

    engine = create_engine("sqlite://")
    try:
        models.Base.metadata.create_all(engine)
        with Session(engine) as db:
            year = models.AcademicYear(id=1, name=f"{first:%Y}–{last:%Y}" if first.year != last.year else str(first.year),
                                       start_date=first, end_date=last)
            dates = {}
            teachers = {}
            db.add(year)
            for day, group, slot, subject, teacher, room in lessons:
                dates.setdefault(group, set()).add(day)
                if teacher and teacher not in teachers:
                    teachers[teacher] = len(teachers) + 1
                    db.add(models.Teacher(id=teachers[teacher], name=teacher))
                db.add(models.ScheduleEntry(group_id=group, academic_year_id=1, schedule_date=day,
                                            time_slot=slot, subject_name=subject, teacher_id=teachers.get(teacher),
                                            room_name=room))
            for group, days in dates.items():
                db.add(models.Group(id=group, number=group, has_saturday=any(day.weekday() == 5 for day in days)))
                db.add(models.GroupTerm(group_id=group, academic_year_id=1, term_number=1, name="Период CSV",
                                        start_date=min(days), end_date=max(days), start_week=1, weeks=53))
            db.flush()
            yield db, year, sorted(dates)
    finally:
        engine.dispose()


def write_timetable_csv(db, year, start, end, groups):
    if not year.start_date <= start <= end <= year.end_date:
        raise HTTPException(422, "Выберите даты внутри учебного года в правильном порядке")
    periods = {}
    selected = set(groups)
    for term in term_groups(db, year.id):
        if term.group.number in selected:
            periods.setdefault(term.group_id, []).append(term)
    teachers = dict(db.query(models.Teacher.id, models.Teacher.name).all())
    entry = models.ScheduleEntry
    rows = []
    for lesson in entries_in_date_range(db, year, start, end).filter(entry.group_id.in_(periods)):
        day = schedule_entry_date(lesson, year)
        term = next((term for term in periods[lesson.group_id]
                     if term.start_date <= day <= term.end_date and lesson.term_id in (None, term.id)), None)
        if term is None:
            continue
        teacher = " / ".join(teachers[key] for key in (lesson.teacher_id, lesson.teacher2_id) if key in teachers)
        values = (lesson.subject_name or "", teacher, " / ".join(entry_room_names(lesson)))
        # Guard against spreadsheet formulas while leaving ordinary lesson text unchanged.
        safe = [("'" + value) if value.lstrip().startswith(("=", "+", "-", "@")) else value for value in values]
        rows.append((day, term.group.number, lesson.time_slot, *safe))
    buffer = StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(("date", "group", "slot", "subject", "teacher", "room"))
    writer.writerows(sorted(rows))
    return buffer.getvalue().encode("utf-8-sig")
