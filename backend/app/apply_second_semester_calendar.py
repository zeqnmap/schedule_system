"""Apply the 7 October 2026 academic calendar to the imported 2026–2027 terms."""

import argparse
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from math import ceil
import json
from pathlib import Path
import re
import sqlite3

from .import_second_semester import build_plans, database_path, monday, normalized, read_load
from .solver import GENERATED_SLOTS_PER_DAY


DAY = timedelta(days=1)
GRAPH_START = date(2026, 9, 1)
SOURCE_TITLE = "График 2026–2027: перерыв в теоретических занятиях"

# Week numbers are the printed numbers in the 07.10.2026 college calendar.
# A/B represent the first/second half of a diagonal cell.
# Numbered workshop cells in the PТО section do not specify days of the week.
# They remain in the theory window, with no particular day marked as unavailable.
THEORY = {
    351: "31-36", 352: "31-36",
    451: "30B-44A", 452: "25B-30 36-44A",
    461: "22-25 34-37", 471: "20-26 29-33 42-46A",
    481: "24B-33A", 482: "24B-30 36-38A", 491: "22B-33A",
    511: "20-30 32-43A", 521: "20-30 32-43", 522: "20-30 32-43",
    551: "24B-25A 29B-30 36-45A", 552: "24B-25A 29B-35A 40B-45A",
    561: "23-25 29-36", 571: "20-21 24-27 37-45",
    581: "37-44", 582: "24-27 32-35", 583: "24B-33A",
    591: "24B-30 33-35A", 611: "20-30 32-44A",
    621: "20-30 32-43", 622: "20-30 32-43",
    641: "20-43", 651: "20-43", 652: "20-43", 661: "20-43",
    681: "20-43", 682: "20-43", 683: "24-29A 33B-36A 41B-44", 691: "20-43",
}
NO_SECOND_TERM = {345, 346, 371, 381, 411, 421, 422, 483}


def days_between(start, end):
    return (start + offset * DAY for offset in range((end - start).days + 1))


def graph_day(token, end):
    match = re.fullmatch(r"(\d+)([AB])?", token)
    week, half = int(match[1]), match[2]
    first = GRAPH_START + timedelta(weeks=week - 1)
    # The PDF has no dated split. Use the first 3 and last 4 calendar days.
    return first + (6 if end and half != "A" else 2 if end else 3 if half == "B" else 0) * DAY


def theory_dates(periods):
    intervals = [(graph_day(first, end=False), graph_day(last, end=True))
                 for first, last in (item.split("-") for item in periods.split())]
    days = {day for start, end in intervals for day in days_between(start, end)}
    return intervals[0][0], intervals[-1][1], days


def weekly_capacity(theory, exceptions, last_weekday, weekly_limit):
    # Count by the weeks printed on the graph; each week uses the group limit.
    days = Counter((day - GRAPH_START).days // 7 + 1 for day in theory
                   if day.weekday() <= last_weekday and day not in exceptions)
    return {week: min(weekly_limit, count * GENERATED_SLOTS_PER_DAY)
            for week, count in sorted(days.items())}


def excel_weeks(row):
    # Some cells divide the annual total (G). Keep the divisor and use
    # the already matched second-semester hours as the numerator.
    formula = re.fullmatch(rf"([MG]){row.row}/(\d+(?:\.\d+)?)", row.weekly_formula)
    if formula:
        weeks = Decimal(formula[2])
        if weeks > 0:
            return weeks
    return None


def update_weekly_plans(db, term_id, loads, subjects, teachers):
    issues = []
    matched = build_plans(loads, subjects, teachers, issues)
    if any(issue.get("blocking") for issue in issues):
        raise ValueError("часть строк книги не сопоставилась со справочником")
    rows_by_number = {row.row: row for row in loads}
    group_divisors = {weeks for row in loads if row.component != "лпз"
                      if (weeks := excel_weeks(row)) is not None}
    calculations = []
    for plan in db.execute("SELECT id,subject_name,total_hours,max_weekly_hours FROM course_plans WHERE term_id=? ORDER BY subject_name", (term_id,)):
        subject = plan["subject_name"]
        expected = matched.get(subject)
        if expected is None or expected["hours"] != plan["total_hours"]:
            calculations.append({"subject": subject, "status": "план отличается от книги"})
            continue
        rows = [rows_by_number[number] for number in expected["rows"]]
        primary = [row for row in rows if row.component != "лпз" and not row.subject.endswith(" лпз")]
        divisors = {weeks for row in primary or rows if (weeks := excel_weeks(row)) is not None}
        source = "формула предмета"
        if len(divisors) > 1:
            assigned_divisors = {weeks for row in primary or rows if not row.vacancy
                                 if (weeks := excel_weeks(row)) is not None}
            if len(assigned_divisors) == 1:
                divisors = assigned_divisors
                source = "формула назначенного преподавателя при расхождении с вакансией"
        if not divisors:
            divisors = group_divisors
            source = "единый делитель группы"
        if len(divisors) != 1:
            calculations.append({"subject": subject, "rows": expected["rows"],
                                 "status": "нет единого делителя", "divisors": sorted(map(str, divisors))})
            continue
        weeks = next(iter(divisors))
        rate = Decimal(plan["total_hours"]) / weeks
        weekly_max = ceil(rate)
        db.execute("UPDATE course_plans SET max_weekly_hours=? WHERE id=?", (weekly_max, plan["id"]))
        calculations.append({
            "subject": subject, "rows": expected["rows"], "status": "рассчитано", "source": source,
            "excel_weeks": str(weeks), "hours_per_week": str(round(rate, 4)), "weekly_max": weekly_max,
        })
    return calculations


def apply_calendar(db, loads=None):
    years = db.execute("""SELECT id,start_date FROM academic_years
                         WHERE replace(replace(name,'–','-'),'—','-')='2026-2027'""").fetchall()
    if len(years) != 1:
        raise ValueError("В базе должен быть один учебный год 2026–2027")
    year = years[0]
    year_id = year["id"]
    anchor = monday(date.fromisoformat(year["start_date"]))
    holidays = {date.fromisoformat(row[0]) for row in db.execute(
        "SELECT day_date FROM academic_days_off WHERE academic_year_id=?", (year_id,)
    )}
    groups = {r["number"]: r for r in db.execute("""SELECT id,number,has_saturday,weekly_hours FROM groups
        WHERE id IN (SELECT group_id FROM group_terms WHERE academic_year_id=?)""", (year_id,))}
    expected = THEORY.keys() | NO_SECOND_TERM
    if groups.keys() != expected:
        raise ValueError(f"Группы графика и учебного года расходятся. Нет в базе: {sorted(expected - groups.keys())}; "
                         f"нет в графике: {sorted(groups.keys() - expected)}")

    subjects = defaultdict(list)
    teachers = defaultdict(list)
    if loads is not None:
        for name, in db.execute("SELECT name FROM subjects"):
            subjects[normalized(name)].append(name)
        for teacher_id, name in db.execute("SELECT id,name FROM teachers WHERE is_active=1"):
            teachers[normalized(name)].append(teacher_id)

    report = []
    for number, group in sorted(groups.items()):
        group_id = group["id"]
        weekly_limit = group["weekly_hours"]
        if not weekly_limit or weekly_limit < 1:
            raise ValueError(f"{number}: у группы отсутствует недельная норма")
        terms = db.execute("""SELECT * FROM group_terms WHERE academic_year_id=? AND group_id=?
            AND term_number IN (1,2) ORDER BY term_number""", (year_id, group_id)).fetchall()
        if [term["term_number"] for term in terms] != [1, 2]:
            raise ValueError(f"{number}: ожидается один первый и один второй семестр")
        first, second = terms
        term_id = second["id"]
        hours = db.execute("SELECT coalesce(sum(total_hours),0) FROM course_plans WHERE term_id=?", (term_id,)).fetchone()[0]
        entries = db.execute("SELECT schedule_date FROM schedule_entries WHERE term_id=?", (term_id,)).fetchall()
        if number in NO_SECOND_TERM:
            if hours or entries or second["is_locked"]:
                raise ValueError(f"{number}: пустой второй семестр имеет данные или заблокирован")
            db.execute("UPDATE group_terms SET is_active=0,weekly_hours_limit=? WHERE id=?", (weekly_limit, term_id))
            report.append({"group": number, "status": "нет второго периода теории", "weekly_limit": weekly_limit})
            continue
        if second["is_locked"]:
            raise ValueError(f"{number}: второй семестр заблокирован")
        periods = THEORY[number]
        start, end, theory = theory_dates(periods)
        if not first["end_date"] or start <= date.fromisoformat(first["end_date"]):
            raise ValueError(f"{number}: начало теории {start:%d.%m.%Y} пересекается с первым семестром")
        if any(not entry[0] or date.fromisoformat(entry[0]) not in theory for entry in entries):
            raise ValueError(f"{number}: во втором семестре есть занятия за пределами нового графика")
        breaks = set(days_between(start, end)) - theory
        existing = {date.fromisoformat(row[0]) for row in db.execute(
            "SELECT day_date FROM group_break_days WHERE academic_year_id=? AND group_id=?", (year_id, group_id)
        )}
        db.executemany("""INSERT INTO group_break_days (academic_year_id,group_id,day_date,title)
            VALUES (?,?,?,?)""", [(year_id, group_id, day.isoformat(), SOURCE_TITLE) for day in sorted(breaks - existing)])
        start_week = (monday(start) - anchor).days // 7 + 1
        weeks = (monday(end) - monday(start)).days // 7 + 1
        db.execute("""UPDATE group_terms SET start_date=?,end_date=?,start_week=?,weeks=?,
            weekly_hours_limit=?,is_active=1 WHERE id=?""",
            (start.isoformat(), end.isoformat(), start_week, weeks, weekly_limit, term_id))
        capacity = weekly_capacity(theory, holidays | existing, 5 if group["has_saturday"] else 4, weekly_limit)
        limit = sum(capacity.values())
        calculations = update_weekly_plans(db, term_id, loads.get(number, []), subjects, teachers) if loads is not None else []
        report.append({
            "group": number, "start": start.isoformat(), "end": end.isoformat(),
            "official_week_ranges": periods, "weekly_limit": weekly_limit,
            "estimated_diagonal_split": any(char in periods for char in "AB"),
            "theory_weeks": len(capacity), "planned_hours": hours,
            "excel_weekly_plans": calculations,
            "capacity_upper_bound": limit, "hours_over_capacity": max(0, hours - limit),
        })
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workbook", type=Path, help="Книга нагрузки для пересчёта недельных часов из формул колонки P")
    parser.add_argument("--db", help="Путь к SQLite. По умолчанию используется база приложения")
    parser.add_argument("--apply", action="store_true", help="Сохранить изменения календаря")
    parser.add_argument("--report", type=Path, help="Сохранить отчёт в новый файл")
    args = parser.parse_args()
    db = None
    try:
        db = sqlite3.connect(database_path(args.db).as_uri() + "?mode=rw", uri=True, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        loads = read_load(args.workbook)[0] if args.workbook else None
        groups = apply_calendar(db, loads)
        output = {
            "status": "applied" if args.apply else "preview",
            "source": "График образовательного процесса 2026–2027 от 07.10.2026",
            "diagonal_rule": "A — первые три календарных дня, B — последние четыре",
            "numbered_workshops": "Сохранены в учебном календаре, точные дни практикума не заданы",
            "groups": groups,
        }
        if args.report:
            with args.report.open("x", encoding="utf-8") as file:
                json.dump(output, file, ensure_ascii=False, indent=2)
        db.execute("COMMIT" if args.apply else "ROLLBACK")
        print(json.dumps(output, ensure_ascii=False, indent=2))
    except (ValueError, sqlite3.Error, OSError) as exc:
        parser.exit(2, f"Календарь не обновлён: {exc}\n")
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    main()
