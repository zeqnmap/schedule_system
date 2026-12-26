"""Plan a CSV import without writing, then apply the validated changes in one transaction."""

from collections import Counter, defaultdict
import csv
from datetime import date
from hashlib import sha256
from io import StringIO
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import select

from .. import models
from ..course_hours import teacher_plan_allocations, unassigned_plan_hours
from .academic_calendar import calendar_week_for_date
from .year_catalog import RESOURCE_MODELS, catalog_links

FileKind = Literal["rooms", "teachers", "groups", "terms", "plans"]
Name = Annotated[str, StringConstraints(min_length=1, max_length=160)]
Positive = Annotated[int, Field(gt=0, le=2_147_483_647)]
Weekly = Annotated[int, Field(ge=1, le=72)]
Hours = Annotated[int, Field(ge=0, le=9999)]
MAX_ROWS = 1500
MAX_FILE_BYTES = 400_000


class RowModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RoomRow(RowModel):
    name: Name
    max_simultaneous_groups: int = Field(default=1, ge=1, le=100)


class TeacherRow(RowModel):
    name: Name
    max_hours_per_week: Weekly = 30
    room: Name | None = None


class GroupRow(RowModel):
    number: Positive
    course: Positive = 1
    weekly_hours: Weekly = 30
    semester_weeks: int = Field(default=20, ge=1, le=53)
    has_saturday: bool = False


class TermRow(RowModel):
    group: Positive
    term: Positive
    start_date: date
    end_date: date
    name: Name | None = None
    weekly_hours_limit: Weekly | None = None


class PlanRow(RowModel):
    group: Positive
    term: Positive
    subject: Name
    total_hours: Hours
    max_weekly_hours: Weekly = 4
    teacher: Name | None = None
    teacher_hours: Hours | None = None
    teacher2: Name | None = None
    teacher2_hours: Hours | None = None
    room: Name | None = None
    room2: Name | None = None
    auto_schedule: bool = True
    requires_room: bool = True


FORMATS = {
    "rooms": RoomRow, "teachers": TeacherRow, "groups": GroupRow, "terms": TermRow, "plans": PlanRow,
}


class RowError(ValueError):
    def __init__(self, column, message):
        super().__init__(message)
        self.column = column


def name_key(name):
    return " ".join(name.casefold().split()) if name else ""


def row_label(kind, row):
    if kind == "plans":
        return f"{row.group} · {row.subject}"
    if kind == "terms":
        return f"{row.group} · семестр {row.term}"
    return str(row.number) if kind == "groups" else row.name


def parse_file(kind, content):
    schema = FORMATS[kind]
    expected = schema.model_fields
    required = {key for key, field in expected.items() if field.is_required()}
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise RowError(None, "Файл больше 400 000 байт.")
    if "\x00" in content:
        raise RowError(None, "Сохраните файл как CSV в кодировке UTF-8.")

    for delimiter in (";", ","):
        reader = csv.reader(StringIO(content.lstrip("\ufeff"), newline=""), delimiter=delimiter, strict=True)
        header = [cell.strip() for cell in next(reader, [])]
        if required.issubset(header) and set(header).issubset(expected) and len(header) == len(set(header)):
            break
    else:
        raise RowError(None, f"Проверьте заголовок по шаблону. Обязательные столбцы: {', '.join(sorted(required))}.")

    while True:
        line = reader.line_num + 1
        try:
            cells = next(reader, None)
        except csv.Error:
            yield line, RowError(None, "Неверные кавычки или слишком длинное поле CSV.")
            return
        if cells is None:
            return
        if not any(cell.strip() for cell in cells):
            continue
        if len(cells) != len(header):
            yield line, RowError(None, "Число полей отличается от заголовка.")
            continue
        values = {key: cell.strip() for key, cell in zip(header, cells) if cell.strip()}
        try:
            yield line, schema.model_validate(values)
        except ValidationError as exc:
            for issue in exc.errors(include_input=False, include_url=False):
                column = issue["loc"][0]
                message = "Заполните обязательное поле." if issue["type"] == "missing" else "Проверьте формат и диапазон значения."
                yield line, RowError(column, message)


class CatalogImport:
    def __init__(self, db, year, files):
        self.db = db
        self.year = year
        self.files = files
        self.rows = []
        self.new = []
        self.links = {kind: set() for kind in RESOURCE_MODELS}
        self.resources = {}
        self.assigned = {}
        for kind, model in RESOURCE_MODELS.items():
            records = defaultdict(list)
            for record in db.scalars(select(model)):
                key = record.number if kind == "groups" else name_key(record.name)
                records[key].append(record)
            self.resources[kind] = records
            self.assigned[kind] = set(db.scalars(catalog_links(kind, year.id)))

        self.terms = defaultdict(list)
        for term in db.scalars(select(models.GroupTerm).filter_by(academic_year_id=year.id, is_active=True)):
            self.terms[term.group].append(term)
        self.plans = defaultdict(list)
        for plan in db.scalars(select(models.CoursePlan).join(models.GroupTerm).where(models.GroupTerm.academic_year_id == year.id)):
            teachers = frozenset(t for t in (plan.teacher, plan.teacher2) if t is not None)
            self.plans[plan.term, name_key(plan.subject_name), teachers].append(plan)

    def match(self, kind, value, column, *, optional=False):
        if value is None:
            return None
        key = value if kind == "groups" else name_key(value)
        matches = self.resources[kind].get(key, [])
        if len(matches) > 1:
            raise RowError(column, "Несколько записей имеют одинаковое имя. Уточните данные в базе колледжа.")
        if not matches and not optional:
            raise RowError(column, "Запись не найдена в базе колледжа или в загруженных файлах.")
        return matches[0] if matches else None

    def resource(self, kind, row):
        fields = row.model_dump(exclude_unset=True)
        lead = "number" if kind == "groups" else "name"
        value = fields.pop(lead)
        if kind == "rooms" and name_key(value) == name_key("Без кабинета"):
            raise RowError(lead, "«Без кабинета» — системное обозначение.")
        if kind == "teachers" and "room" in fields:
            fields["room"] = self.match("rooms", fields["room"], "room")
        record = self.match(kind, value, lead, optional=True)
        if record:
            for column, wanted in fields.items():
                if getattr(record, column) != wanted:
                    raise RowError(column, "Запись уже существует с другим значением. Проверьте файл или исправьте запись в базе.")
            if record.id in self.assigned[kind] or record in self.links[kind]:
                return "duplicate"
            result = "link"
        else:
            record = RESOURCE_MODELS[kind](**{lead: value}, **row.model_dump(exclude={lead, "room"}))
            if kind == "teachers":
                record.room = fields.get("room")
            key = value if kind == "groups" else name_key(value)
            self.resources[kind][key].append(record)
            self.new.append(record)
            result = "create"
        self.links[kind].add(record)
        return result

    def term(self, row):
        group = self.match("groups", row.group, "group")
        if not self.year.start_date <= row.start_date <= row.end_date <= self.year.end_date:
            raise RowError("start_date", "Даты семестра должны быть по порядку и внутри выбранного учебного года.")
        terms = self.terms[group]
        same_number = [term for term in terms if term.term_number == row.term]
        if same_number:
            if len(same_number) == 1:
                term = same_number[0]
                fields = {"start_date": row.start_date, "end_date": row.end_date}
                fields.update(row.model_dump(include={"name", "weekly_hours_limit"}, exclude_unset=True))
                if all(getattr(term, key) == value for key, value in fields.items()):
                    return "duplicate"
            raise RowError("term", "Для этой группы уже есть семестр с таким номером и другими параметрами.")
        if any(term.start_date is None or term.end_date is None
               or term.start_date <= row.end_date and term.end_date >= row.start_date for term in terms):
            raise RowError("start_date", "Период пересекается с другим семестром группы или его даты не заданы.")
        start = calendar_week_for_date(self.year.start_date, row.start_date)
        end = calendar_week_for_date(self.year.start_date, row.end_date)
        term = models.GroupTerm(
            academic_year_id=self.year.id, group=group, term_number=row.term,
            name=row.name or f"{row.term} семестр", weekly_hours_limit=row.weekly_hours_limit,
            start_date=row.start_date, end_date=row.end_date, start_week=start, weeks=end - start + 1,
            is_active=True, is_locked=False,
        )
        self.new.append(term)
        terms.append(term)
        return "create"

    def plan(self, row):
        group = self.match("groups", row.group, "group")
        terms = [term for term in self.terms[group] if term.term_number == row.term]
        if len(terms) != 1:
            raise RowError("term", "Для группы нужен один действующий семестр с этим номером.")
        term = terms[0]
        teacher = self.match("teachers", row.teacher, "teacher")
        teacher2 = self.match("teachers", row.teacher2, "teacher2")
        if teacher2 and (not teacher or teacher is teacher2):
            raise RowError("teacher2", "Укажите двух разных преподавателей, начиная с основного.")
        room = self.match("rooms", row.room, "room")
        room2 = self.match("rooms", row.room2, "room2")
        if room2 and (room2 is room or not teacher2):
            raise RowError("room2", "Для второго помещения укажите второго преподавателя и отдельный кабинет.")
        if not row.requires_room and (room or room2):
            raise RowError("room", "Уберите кабинеты или включите признак requires_room.")
        for person, hours, column in (
            (teacher, row.teacher_hours, "teacher_hours"), (teacher2, row.teacher2_hours, "teacher2_hours"),
        ):
            if hours is not None and (not person or hours > row.total_hours):
                raise RowError(column, "Часы требуют назначения преподавателя и не могут превышать общие часы группы.")
        if teacher and not teacher2 and row.teacher_hours not in (None, row.total_hours):
            raise RowError("teacher_hours", "Для одного преподавателя укажите все часы группы или оставьте поле пустым.")
        if row.auto_schedule and row.total_hours and not teacher:
            raise RowError("teacher", "Назначьте преподавателя или отключите auto_schedule для этой строки.")
        if row.auto_schedule and teacher2 and any(
                hours not in (None, row.total_hours) for hours in (row.teacher_hours, row.teacher2_hours)):
            raise RowError("auto_schedule", "При раздельной нагрузке преподавателей отключите автогенерацию.")

        subject = self.match("subjects", row.subject, "subject", optional=True)
        key = (term, name_key(row.subject), frozenset(t for t in (teacher, teacher2) if t is not None))
        fields = {
            "total_hours": row.total_hours, "max_weekly_hours": row.max_weekly_hours,
            "room_name": room.name if room else None, "room2_name": room2.name if room2 else None,
            "auto_schedule": row.auto_schedule, "requires_room": row.requires_room,
        }
        hours = row.teacher_hours if teacher2 else row.total_hours if teacher else None
        matches = self.plans[key]
        if matches:
            if len(matches) == 1:
                plan = matches[0]
                if plan in self.new:
                    prior_hours = (plan.teacher_hours, plan.teacher2_hours)
                else:
                    allocations = teacher_plan_allocations(plan)
                    prior_hours = (allocations.get(plan.teacher_id), allocations.get(plan.teacher2_id))
                wanted_hours = (
                    hours if hours is not None else row.total_hours if teacher else None,
                    row.teacher2_hours if row.teacher2_hours is not None else row.total_hours if teacher2 else None,
                )
                if plan in self.new:
                    prior_hours = tuple(value if value is not None else row.total_hours if person else None
                                        for value, person in zip(prior_hours, (plan.teacher, plan.teacher2)))
                has_vacancy = plan not in self.new and unassigned_plan_hours(plan)
                if (plan.teacher is teacher and plan.teacher2 is teacher2 and prior_hours == wanted_hours
                        and not has_vacancy
                        and all(getattr(plan, column) == value for column, value in fields.items())):
                    return "duplicate"
            raise RowError("subject", "Найден план с теми же группой, семестром, предметом и преподавателями, но с другими данными.")
        if term.is_locked:
            raise RowError("term", "Новый план нельзя добавить в завершённый семестр.")
        if term.id is not None:
            entry = models.ScheduleEntry
            names = self.db.scalars(select(entry.subject_name).where(
                entry.term_id == term.id, entry.plan_id.is_(None),
            ).distinct())
            if any(name_key(name) == key[1] for name in names):
                raise RowError("subject", "Укажите учебный план в ранее сохранённых занятиях по этому предмету.")

        if subject is None:
            subject = models.Subject(name=row.subject)
            self.resources["subjects"][name_key(row.subject)].append(subject)
            self.new.append(subject)
        if subject.id not in self.assigned["subjects"]:
            self.links["subjects"].add(subject)
        plan = models.CoursePlan(
            group=group, term=term, academic_year_id=self.year.id, subject_name=subject.name,
            teacher=teacher, teacher2=teacher2, teacher_hours=hours, teacher2_hours=row.teacher2_hours, **fields,
        )
        matches.append(plan)
        self.new.append(plan)
        return "create"

    def inspect(self):
        for kind in FORMATS:
            if kind not in self.files:
                continue
            try:
                for line, row in parse_file(kind, self.files[kind]):
                    if len(self.rows) >= MAX_ROWS:
                        self.add_row(kind, line, "", "error", None, f"За один импорт обработайте до {MAX_ROWS} строк отчёта.")
                        return self.report()
                    if isinstance(row, RowError):
                        self.add_row(kind, line, "", "error", row.column, str(row))
                        continue
                    label = row_label(kind, row)
                    try:
                        if kind == "terms":
                            outcome = self.term(row)
                        elif kind == "plans":
                            outcome = self.plan(row)
                        else:
                            outcome = self.resource(kind, row)
                    except RowError as exc:
                        self.add_row(kind, line, label, "error", exc.column, str(exc))
                    else:
                        self.add_row(kind, line, label, outcome, None, None)
            except (RowError, csv.Error) as exc:
                self.add_row(kind, 1, "", "error", None, str(exc))
        return self.report()

    def add_row(self, kind, line, label, status, column, message):
        self.rows.append(dict(file=kind, line=line, label=label, status=status, column=column, message=message))

    def report(self):
        counts = Counter(row["status"] for row in self.rows)
        summary = {status: counts[status] for status in ("create", "link", "duplicate", "error")}
        revision = sha256(json.dumps(
            [self.year.id, str(self.year.start_date), str(self.year.end_date), self.files, self.rows],
            sort_keys=True, ensure_ascii=False,
        ).encode()).hexdigest()
        return dict(rows=self.rows, summary=summary, revision=revision)

    def save(self):
        self.db.add_all(self.new)
        self.db.flush()
        for kind, records in self.links.items():
            if records:
                table = models.YEAR_CATALOG_TABLES[kind]
                self.db.execute(table.insert(), [
                    {"academic_year_id": self.year.id, "resource_id": record.id}
                    for record in records
                ])
        self.db.commit()
