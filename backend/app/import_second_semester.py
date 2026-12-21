"""Preview or import the 2026–2027 second-semester workload into the site's SQLite database.

Run from the application directory: python -m backend.app.import_second_semester --help
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
import posixpath
import re
import sqlite3
import sys
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from sqlalchemy.engine import make_url

from .course_hours import equal_group_and_teacher_hours
from .database import SQLALCHEMY_DATABASE_URL
from .solver import GENERATED_SLOTS_PER_DAY


NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
SHEET = "2026_2027"
HEADINGS = {
    "B": "группа", "D": "компонент", "F": "учебные предметы",
    "M": "2-й семестр", "N": "из них лпз3", "W": "вакансия", "X": "преподаватель",
}
INCLUDED = {"общеобразовательный", "профессиональный", "лпз"}
FIELD_NAMES = (
    "total_hours", "max_weekly_hours", "teacher_id", "teacher2_id", "teacher_hours",
    "teacher2_hours", "auto_schedule",
)
DAY = timedelta(days=1)


@dataclass(frozen=True)
class Load:
    row: int
    subject: str
    component: str
    hours: int
    lab_hours: int
    teacher: str
    status: str
    weekly_formula: str = ""

    @property
    def vacancy(self):
        return not self.teacher or "вакансия" in self.status


def normalized(value):
    return " ".join((value or "").casefold().replace("ё", "е").split())


def cells(row, shared, columns):
    result = {}
    for cell in row:
        column = re.match(r"[A-Z]+", cell.get("r", ""))
        if not column or column[0] not in columns:
            continue
        value = cell.findtext(NS + "v", "").strip()
        kind = cell.get("t")
        if kind == "s" and value:
            value = shared[int(value)].strip()
        elif kind == "inlineStr":
            value = "".join(t.text or "" for t in cell.iter(NS + "t")).strip()
        elif kind == "e":
            raise ValueError(f"{SHEET}!{cell.get('r')}: ошибка Excel {value}")
        result[column[0]] = value
    return result


def integer_hours(value, address):
    if not value:
        return 0
    if not re.fullmatch(r"[0-9]+(?:\.0+)?", value):
        raise ValueError(f"{address}: ожидалось целое неотрицательное количество часов, получено {value!r}")
    return int(Decimal(value))


def read_load(path):
    loads = defaultdict(list)
    exclusions = Counter()
    with ZipFile(path) as book:
        workbook = ET.fromstring(book.read("xl/workbook.xml"))
        sheets = [s for s in workbook.iter(NS + "sheet") if s.get("name") == SHEET]
        if len(sheets) != 1:
            raise ValueError(f"В книге должен быть один лист {SHEET}")
        relations = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
        targets = {rel.get("Id"): rel.get("Target") for rel in relations}
        target = targets[sheets[0].get(REL_ID)]
        member = target.lstrip("/") if target.startswith("/") else posixpath.normpath(f"xl/{target}")
        shared = []
        if "xl/sharedStrings.xml" in book.namelist():
            strings = ET.fromstring(book.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in item.iter(NS + "t")) for item in strings]
        with book.open(member) as sheet:
            valid_header = False
            for event, node in ET.iterparse(sheet, events=("start", "end")):
                if event == "start" and node.tag == NS + "sheetData":
                    sheet_data = node
                if event != "end" or node.tag != NS + "row":
                    continue
                number = int(node.get("r"))
                values = cells(node, shared, HEADINGS)
                sheet_data.remove(node)
                if number == 1:
                    if any(normalized(values.get(col)) != text for col, text in HEADINGS.items()):
                        raise ValueError(f"Заголовки листа {SHEET} не соответствуют ожидаемому формату")
                    valid_header = True
                    continue
                group = values.get("B", "")
                if not re.fullmatch(r"[0-9]+", group):
                    continue
                hours = integer_hours(values.get("M"), f"{SHEET}!M{number}")
                if not hours:
                    continue
                component = normalized(values.get("D"))
                subject = normalized(values.get("F"))
                if component not in INCLUDED:
                    exclusions[component or "без компонента"] += 1
                    continue
                if re.search(r"\bпракт[иы]кум\w*\b", subject):
                    exclusions["практикумы"] += 1
                    continue
                if subject.startswith("учебная практика") or subject in {"преддипломная", "технологическая"}:
                    exclusions["практики"] += 1
                    continue
                if not subject:
                    raise ValueError(f"{SHEET}!F{number}: отсутствует название предмета")
                lab = integer_hours(values.get("N"), f"{SHEET}!N{number}")
                if lab > hours:
                    raise ValueError(f"{SHEET}!N{number}: часы ЛПЗ превышают часы предмета")
                weekly_formula = node.findtext(f"{NS}c[@r='P{number}']/{NS}f") or ""
                loads[int(group)].append(Load(
                    number, subject, component, hours, lab,
                    normalized(values.get("X")), normalized(values.get("W")), weekly_formula,
                ))
        if not valid_header or not loads:
            raise ValueError(f"На листе {SHEET} нет строк для импорта")
    return loads, exclusions


def balance_vacancy(assigned, vacant):
    """Fill two named subgroups only when whole vacancy rows can make them equal."""
    if len(assigned) != 2 or not vacant:
        return False
    first, second = assigned
    total = sum(assigned.values()) + sum(vacant)
    if total % 2:
        return False
    target = total // 2
    missing = target - assigned[first]
    if min(missing, target - assigned[second]) < 0:
        return False
    possible = {0}
    for hours in vacant:
        possible |= {n + hours for n in possible if n + hours <= missing}
    if missing not in possible:
        return False
    assigned[first] = assigned[second] = target
    return True


def group_charges(named, vacant):
    """Return group hours and hours still awaiting a teacher."""
    if balance_vacancy(named, vacant):
        return max(named.values()), 0
    if not vacant:
        return max(named.values()), 0
    if not named:
        return max(vacant), sum(vacant)
    if len(named) == 1:
        assigned = next(iter(named.values()))
        # A full-size vacancy describes the other subgroup; smaller
        # uncovered portions extend the group workload.
        paired = assigned in vacant
        extra = sum(vacant) - (assigned if paired else 0)
        if paired and len(vacant) >= 3 and (sum(vacant) - assigned) % 2 == 0:
            rest = list(vacant)
            rest.remove(assigned)
            if len(rest) == 2 and rest[0] == rest[1]:
                extra = rest[0]
        return max(assigned + extra, max(vacant)), sum(vacant)
    return max(*named.values(), *vacant), sum(vacant)


def build_plans(loads, subjects, teachers, issues):
    grouped = defaultdict(list)
    for row in loads:
        key = row.subject
        if key == "допризывная и медицинская подготовка девушки":
            key = "допризывная и медицинская подготовка"
        if key not in subjects and key.endswith(" лпз"):
            key = key.removesuffix(" лпз")
        matches = subjects.get(key, [])
        if len(matches) != 1:
            issues.append({"subject": row.subject, "rows": [row.row], "reason": "предмет отсутствует или неоднозначен в справочнике", "blocking": True})
            continue
        grouped[matches[0]].append(row)
    result = {}
    for subject, rows in sorted(grouped.items()):
        unique = {}
        for row in rows:
            key = (row.component, row.hours, row.lab_hours, row.teacher, row.status,
                   row.subject.endswith(" лпз"))
            unique.setdefault(key, row)
        rows = list(unique.values())
        labs = [r for r in rows if r.component == "лпз" or r.subject.endswith(" лпз")]
        main = [r for r in rows if r not in labs]
        included_labs = []
        if main:
            capacity = max(r.lab_hours for r in main)
            included_labs = [r for r in labs if r.hours <= capacity]
        load_rows = [r for r in rows if r not in included_labs]
        named = Counter()
        vacant = []
        reasons = []
        for row in load_rows:
            matches = teachers.get(row.teacher, [])
            if row.vacancy or len(matches) != 1:
                vacant.append(row.hours)
                if not row.vacancy:
                    reasons.append(f"преподаватель из X{row.row} отсутствует или неоднозначен")
            else:
                named[matches[0]] += row.hours
        total, unassigned = group_charges(named, vacant)
        for row in included_labs:
            matches = teachers.get(row.teacher, [])
            if row.vacancy or len(matches) != 1:
                unassigned += row.hours
                continue
            teacher = matches[0]
            covering = any(
                not mr.vacancy and mr.teacher == row.teacher and mr.lab_hours >= row.hours
                for mr in main
            )
            if not covering:
                named[teacher] += row.hours
        if unassigned:
            reasons.append(f"часы без однозначного назначения: {unassigned}")
        if not unassigned and not equal_group_and_teacher_hours(total, named.values()):
            reasons.append("нагрузка преподавателей отличается от часов группы, в том числе возможное отдельное ЛПЗ")
        if len(named) > 2:
            issues.append({"subject": subject, "rows": [r.row for r in rows],
                           "reason": "в базе есть место только для двух преподавателей", "blocking": True})
            continue
        allocations = sorted(named.items(), key=lambda item: (-item[1], item[0]))
        if reasons:
            issues.append({"subject": subject, "rows": [r.row for r in rows], "reason": "; ".join(reasons)})
        result[subject] = {
            "hours": total, "allocations": allocations, "unassigned": unassigned,
            "auto_schedule": not reasons, "rows": [r.row for r in rows],
        }
    return result


def monday(day):
    return day - timedelta(days=day.weekday())


def calendar(earliest, horizon, hours, weekly_limit, days, days_off, reserved):
    if not 0 < weekly_limit <= days * GENERATED_SLOTS_PER_DAY:
        raise ValueError(f"недельный лимит {weekly_limit} не помещается в {days} учебных дней")
    daily, remainder = divmod(weekly_limit, days)
    start = None
    load_by_week = Counter()
    day = earliest
    while day <= horizon:
        weekday = day.weekday()
        if weekday < days and day not in days_off:
            start = start or day
            week = monday(day)
            week_key = week.isoformat()
            free = max(0, daily + (weekday < remainder) - reserved.get(day, 0))
            weekly_reservations = sum(
                reserved.get(week + timedelta(days=offset), 0)
                for offset in range(days)
                if earliest <= week + timedelta(days=offset) <= horizon
                and week + timedelta(days=offset) not in days_off
            )
            taken = min(hours, free, max(0, weekly_limit - weekly_reservations - load_by_week[week_key]))
            hours -= taken
            load_by_week[week_key] += taken
            if hours == 0:
                return start, day, dict(load_by_week)
        day += DAY
    raise ValueError(f"в доступном календаре осталось неразмещённых часов: {hours}")


def database_path(arg):
    if arg:
        return Path(arg).resolve()
    url = make_url(SQLALCHEMY_DATABASE_URL)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:" or url.query:
        raise ValueError("Укажите путь к существующей SQLite-базе через --db")
    return Path(url.database).resolve()


def semester_import(db, loads, exclusions, skip_unfit=False, allow_after_year_end=False):
    years = db.execute("SELECT id, start_date, end_date FROM academic_years WHERE replace(replace(name,'–','-'),'—','-')='2026-2027'").fetchall()
    if len(years) != 1:
        raise ValueError("В базе должен быть ровно один учебный год 2026–2027")
    year = years[0]
    year_id = year["id"]
    anchor = monday(date.fromisoformat(year["start_date"]))
    cutoff = date.fromisoformat(year["end_date"])
    horizon = cutoff + timedelta(weeks=12)
    subjects = defaultdict(list)
    for row in db.execute("SELECT name FROM subjects"):
        subjects[normalized(row["name"])].append(row["name"])
    teachers = defaultdict(list)
    for row in db.execute("SELECT id,name FROM teachers WHERE is_active=1"):
        teachers[normalized(row["name"])].append(row["id"])
    holiday = {date.fromisoformat(row[0]) for row in db.execute(
        "SELECT day_date FROM academic_days_off WHERE academic_year_id=?", (year_id,)
    )}
    breaks = defaultdict(set)
    for group_id, day in db.execute("SELECT group_id,day_date FROM group_break_days WHERE academic_year_id=?", (year_id,)):
        breaks[group_id].add(date.fromisoformat(day))
    curator = defaultdict(set)
    for hour in db.execute("""SELECT id,day_of_week,time_slot,duration FROM curator_hours
        WHERE is_active=1 AND (group_id IS NULL OR group_id=0)"""):
        curator[hour["day_of_week"] - 1].add((hour["id"], hour["time_slot"], hour["duration"]))
    hidden = defaultdict(set)
    for group_id, hour_id, day in db.execute("""SELECT group_id,curator_hour_id,schedule_date
        FROM group_curator_hour_overrides WHERE is_hidden=1"""):
        hidden[group_id].add((hour_id, day))

    groups = db.execute("SELECT id,number,weekly_hours,has_saturday FROM groups ORDER BY number").fetchall()
    terms = defaultdict(list)
    for term in db.execute("SELECT * FROM group_terms WHERE academic_year_id=?", (year_id,)):
        terms[term["group_id"], term["term_number"]].append(term)
    extra = sorted(loads.keys() - {g["number"] for g in groups})
    report = {"excluded": dict(exclusions), "blocking": [], "skipped": [], "warnings": [], "groups": []}
    if extra:
        report["blocking"].append(f"Группы с нагрузкой отсутствуют в базе: {extra}")
    for group in groups:
        gid, number = group["id"], group["number"]
        issues = []
        plans = build_plans(loads.get(number, []), subjects, teachers, issues)
        hours = sum(p["hours"] for p in plans.values())
        limit = group["weekly_hours"]
        first, second = terms[gid, 1], terms[gid, 2]
        info = {"group": number, "hours": hours, "weekly_limit": limit, "issues": issues, "plans": plans}
        report["groups"].append(info)
        if not first and not loads.get(number) and not second:
            info["status"] = "нет первого семестра в этом учебном году и нагрузки в книге"
            continue
        try:
            if any(issue.get("blocking") for issue in issues):
                raise ValueError("часть строк не удалось сопоставить. См. замечания по предметам")
            if len(first) != 1 or not first[0]["end_date"] or len(second) > 1:
                raise ValueError("нужен один первый семестр с датой окончания и максимум один второй")
            first_day = date.fromisoformat(first[0]["end_date"])
            # The generator selects one term per group per Monday-based week.
            first_last_week = anchor + timedelta(weeks=first[0]["start_week"] + first[0]["weeks"] - 2)
            earliest = max(monday(first_day), first_last_week) + timedelta(weeks=1)
            days = 6 if group["has_saturday"] else 5
            blocked = {}
            day = earliest
            while day <= horizon:
                slots = {
                    slot for hour_id, first_slot, duration in curator[day.weekday()]
                    if (hour_id, day.isoformat()) not in hidden[gid]
                    for slot in range(max(1, first_slot), min(GENERATED_SLOTS_PER_DAY + 1, first_slot + duration))
                }
                if slots:
                    blocked[day] = len(slots)
                day += DAY
            start, end, weekly = calendar(earliest, horizon, hours, limit, days, holiday | breaks[gid], blocked)
            start_week = (monday(start) - anchor).days // 7 + 1
            weeks = (monday(end) - monday(start)).days // 7 + 1
            values = (start.isoformat(), end.isoformat(), start_week, weeks)
            info.update(start=values[0], end=values[1], weeks=weeks, weekly_course_hours=weekly)
            if end > cutoff:
                message = (
                    f"Группа {number}: расчётное окончание {end:%d.%m.%Y} "
                    f"позже окончания учебного года {cutoff:%d.%m.%Y}"
                )
                info["status"] = "даты выходят за пределы учебного года"
                if allow_after_year_end:
                    report["warnings"].append(message)
                else:
                    report["skipped" if skip_unfit else "blocking"].append(message)
                    continue
            if hours == 0:
                info["status"] = "нулевая нагрузка, однодневный период"
            if second:
                term = second[0]
                term_id = term["id"]
                existing = db.execute("SELECT * FROM course_plans WHERE term_id=?", (term_id,)).fetchall()
                expected = (term["start_date"], term["end_date"], term["start_week"], term["weeks"])
                if term["is_locked"] or not term["is_active"]:
                    raise ValueError("второй семестр закрыт или отключён")
                if expected != values:
                    occupied = db.execute("SELECT 1 FROM schedule_entries WHERE term_id=? LIMIT 1", (term_id,)).fetchone()
                    if existing or occupied:
                        raise ValueError("существующий второй семестр с данными имеет другие даты")
                    db.execute("UPDATE group_terms SET start_date=?,end_date=?,start_week=?,weeks=? WHERE id=?", (*values, term_id))
                    info["term_action"] = "update_empty"
                else:
                    info["term_action"] = "keep"
            else:
                existing = []
                term_id = db.execute("""INSERT INTO group_terms
                    (academic_year_id,group_id,term_number,name,start_date,end_date,start_week,weeks,is_active,is_locked)
                    VALUES (?,?,2,'2 семестр',?,?,?,?,1,0)""", (year_id, gid, *values)).lastrowid
                info["term_action"] = "create"
            existing_by_subject = defaultdict(list)
            for row in existing:
                if row["group_id"] != gid or row["academic_year_id"] != year_id:
                    raise ValueError("найден учебный план с противоречивой привязкой к семестру")
                existing_by_subject[normalized(row["subject_name"])].append(row)
            for subject, plan in plans.items():
                allocations = plan["allocations"] + [(None, None)] * (2 - len(plan["allocations"]))
                (teacher1, hours1), (teacher2, hours2) = allocations
                if teacher2 is None and plan["unassigned"]:
                    hours2 = plan["unassigned"]
                weekly_max = max(1, (plan["hours"] + weeks - 1) // weeks)
                row_values = (plan["hours"], weekly_max, teacher1, teacher2, hours1, hours2, int(plan["auto_schedule"]))
                previous = existing_by_subject.pop(normalized(subject), [])
                if previous:
                    if len(previous) != 1 or tuple(previous[0][field] for field in FIELD_NAMES) != row_values:
                        raise ValueError(f"имеющийся учебный план отличается: {subject}")
                    plan["action"] = "keep"
                    continue
                db.execute(f"""INSERT INTO course_plans
                    (group_id,term_id,academic_year_id,subject_name,{','.join(FIELD_NAMES)},requires_room)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,1)""", (gid, term_id, year_id, subject, *row_values))
                plan["action"] = "create"
            if existing_by_subject:
                raise ValueError(f"во втором семестре есть другие учебные планы: {', '.join(existing_by_subject)}")
        except ValueError as error:
            report["blocking"].append(f"Группа {number}: {error}")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path, help="Оригинальная книга нагрузки .xlsm")
    parser.add_argument("--db", help="Путь к SQLite. По умолчанию используется база приложения")
    parser.add_argument("--apply", action="store_true", help="Записать изменения. Без флага изменения откатываются")
    year_limit = parser.add_mutually_exclusive_group()
    year_limit.add_argument("--allow-after-year-end", action="store_true",
                            help="Разрешить окончание семестра позже даты окончания учебного года")
    year_limit.add_argument("--skip-unfit", action="store_true", help="Пропустить группы, выходящие за границу учебного года")
    parser.add_argument("--report", type=Path, help="Сохранить подробный JSON в новый файл")
    args = parser.parse_args()
    try:
        path = database_path(args.db)
        loads, exclusions = read_load(args.workbook)
        if args.report and args.report.exists():
            raise ValueError(f"Файл отчёта уже существует: {args.report}")
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            report = semester_import(db, loads, exclusions, args.skip_unfit, args.allow_after_year_end)
            apply = args.apply and not report["blocking"]
            if report["blocking"]:
                report["status"] = "blocked"
            elif apply:
                report["status"] = "applied_partial" if report["skipped"] else "applied"
            else:
                report["status"] = "preview"
            if args.report:
                with args.report.open("x", encoding="utf-8") as file:
                    json.dump(report, file, ensure_ascii=False, indent=2)
            db.execute("COMMIT" if apply else "ROLLBACK")
        finally:
            db.close()
    except (ValueError, KeyError, OSError, sqlite3.Error, BadZipFile, ET.ParseError) as error:
        print(f"Импорт прерван: {error}", file=sys.stderr)
        return 2
    for group in report["groups"]:
        issues = len(group["issues"])
        print(f"{group['group']}: {group.get('start', '—')} — {group.get('end', '—')}, "
              f"{group['hours']} ч, лимит {group['weekly_limit']} ч/нед., "
              f"{len(group['plans'])} предметов, замечаний {issues}")
        if not args.report:
            for issue in group["issues"]:
                print(f"  {issue['subject']}: {issue['reason']} (строки {issue['rows']})")
    for error in report["blocking"] + report["skipped"] + report["warnings"]:
        print(error, file=sys.stderr)
    print(f"Результат: {report['status']}")
    return 2 if report["blocking"] else 0


if __name__ == "__main__":
    sys.exit(main())
