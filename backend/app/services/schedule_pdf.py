"""Render group and teacher timetables as PDFs."""

import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional
from xml.sax.saxutils import escape

from fastapi import HTTPException
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy.orm import Session

from .. import models
from ..data_access import common_curator_hour_filter, entries_in_date_range, group_has_classes_on_date, in_academic_year
from ..schedule_slots import DEFAULT_GRID_SLOTS
from .academic_calendar import calendar_week_for_date
from .pdf_service import PdfService
from .schedule_validation import entry_room_names

fit_pdf_cell = PdfService.fit_cell


@dataclass(frozen=True)
class PdfGrid:
    default_slots: int
    visible_slots: int | None = None
    week_number: int | None = None
    group_id: int | None = None

    def slots_for(self, week_number: int, group_id: int | None = None) -> int:
        if self.week_number is not None and self.week_number != week_number:
            return self.default_slots
        if group_id is not None and self.group_id is not None and self.group_id != group_id:
            return self.default_slots
        return max(self.default_slots, self.visible_slots or 0)


def timetable_entries(db, year, academic_year_id, week_number, day, start_date, end_date):
    entry = models.ScheduleEntry
    query = db.query(entry)
    if start_date and end_date:
        if year is not None:
            query = entries_in_date_range(db, year, start_date, end_date)
        else:
            query = query.filter(entry.schedule_date.between(start_date, end_date))
    else:
        query = query.filter(entry.week_number == week_number)
    if academic_year_id is not None and not (year is not None and start_date and end_date):
        query = query.filter(in_academic_year(entry, academic_year_id))
    if day is not None:
        query = query.filter(entry.day_of_week == day)
    return query


def timetable_entries_by_day(entries, year, by_date):
    by_day = defaultdict(list)
    monday = year.start_date - timedelta(days=year.start_date.weekday()) if year is not None else None
    for entry in entries:
        day = entry.day_of_week
        if by_date:
            day = entry.schedule_date
            if day is None and monday is not None and entry.week_number and entry.day_of_week:
                day = monday + timedelta(days=(entry.week_number - 1) * 7 + entry.day_of_week - 1)
        by_day[day].append(entry)
    return by_day


def build_schedule_pdf(db: Session, week_number: int, day: Optional[int] = None, schedule_date: Optional[date] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, group_number: Optional[int] = None, *, grid: PdfGrid | None = None):
    PdfService.register_schedule_fonts()
    group_query = db.query(models.Group)
    if group_number is not None:
        group_query = group_query.filter(models.Group.number == group_number)
    group_records = {group.id: group for group in group_query.all()}
    if group_number is not None and not group_records:
        raise HTTPException(status_code=404, detail="Группа не найдена")
    group_numbers = {group_id: group.number for group_id, group in group_records.items()}
    teachers = {teacher.id: teacher.name for teacher in db.query(models.Teacher).all()}
    year = db.query(models.AcademicYear).filter_by(id=academic_year_id).first() if academic_year_id else db.query(models.AcademicYear).filter_by(is_active=True).first()
    academic_year_id = year.id if year else academic_year_id
    curator_hours = db.query(models.CuratorHour).filter(models.CuratorHour.is_active.is_(True), common_curator_hour_filter()).all()
    curator_overrides = {
        (item.group_id, item.curator_hour_id, item.schedule_date): item
        for item in db.query(models.GroupCuratorHourOverride).all()
    }
    query = timetable_entries(db, year, academic_year_id, week_number, day, start_date, end_date)
    if group_number is not None:
        query = query.filter(models.ScheduleEntry.group_id.in_(group_records))
    entries = query.order_by(
        models.ScheduleEntry.day_of_week,
        models.ScheduleEntry.group_id,
        models.ScheduleEntry.time_slot,
    ).all()
    entries_by_day = timetable_entries_by_day(entries, year, by_date=bool(start_date and end_date))
    available_days = {entry.day_of_week for entry in entries}
    available_days.update(item.day_of_week for item in curator_hours)
    if grid and grid.group_id in group_records and not day and not (start_date and end_date):
        available_days.update(range(1, 7 if group_records[grid.group_id].has_saturday else 6))
    if start_date and end_date:
        range_dates, cursor = [], start_date
        while cursor <= end_date:
            if cursor.isoweekday() <= 6: range_dates.append((cursor.isoweekday(), cursor))
            cursor += timedelta(days=1)
        render_days = range_dates
    else:
        render_days = [(item, None) for item in ([day] if day else sorted(available_days) or list(range(1, 6)))]
    day_names = ["ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ", "ПЯТНИЦА", "СУББОТА"]
    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=8 * mm,
        rightMargin=8 * mm,
        topMargin=9 * mm,
        bottomMargin=9 * mm,
    )
    title = ParagraphStyle("PdfTitle", fontName="ScheduleFont", fontSize=16, leading=19, alignment=1, textColor=colors.HexColor("#0f172a"), spaceAfter=2)
    subtitle = ParagraphStyle("PdfSubtitle", fontName="ScheduleFont", fontSize=11, leading=14, alignment=1, textColor=colors.HexColor("#475569"), spaceAfter=2)
    story = []

    for index, (selected_day, range_selected_date) in enumerate(render_days):
        selected_date = range_selected_date or (schedule_date if day == selected_day and schedule_date else (
            year.start_date - timedelta(days=year.start_date.isoweekday() - 1) + timedelta(days=(week_number - 1) * 7 + selected_day - 1)
            if year else None
        ))
        actual_week = calendar_week_for_date(year.start_date, selected_date) if year and selected_date else week_number
        date_line = f"ДАТА: {selected_date.strftime('%d.%m.%Y')}" if selected_date else ""
        story.extend([
            Paragraph("РАСПИСАНИЕ ЗАНЯТИЙ", title),
            Paragraph(date_line, subtitle) if date_line else Spacer(1, 1 * mm),
            Paragraph(f"{day_names[selected_day - 1]}  •  НЕДЕЛЯ {actual_week}", subtitle),
            Spacer(1, 3 * mm),
        ])

        day_entries = entries_by_day[range_selected_date or selected_day]
        day_curators = [item for item in curator_hours if item.day_of_week == selected_day]
        specific_slots = {
            (item.group_id, item.time_slot + offset)
            for item in day_curators
            if item.group_id not in (0, None)
            for offset in range(item.duration)
        }
        rows_by_group = {}
        occupied_slots = defaultdict(set)

        for entry in day_entries:
            if not group_has_classes_on_date(db, entry.group_id, academic_year_id, selected_date):
                continue
            teacher_name = teachers.get(entry.teacher_id, "Не назначен")
            if entry.teacher2_id:
                teacher_name += f" / {teachers.get(entry.teacher2_id, '')}"
            rows_by_group.setdefault(entry.group_id, []).append((
                entry.time_slot,
                0,
                [str(group_numbers.get(entry.group_id, entry.group_id)), str(entry.time_slot), entry.subject_name or "-", " / ".join(entry_room_names(entry)) or "-", teacher_name],
                False,
            ))
            occupied_slots[entry.group_id].add(entry.time_slot)

        for item in day_curators:
            target_groups = [item.group_id] if item.group_id not in (0, None) else [group_id for group_id in group_numbers if (group_id, item.time_slot) not in specific_slots]
            target_groups = [group_id for group_id in target_groups if group_id in group_records]
            for group_id in target_groups:
                if not group_has_classes_on_date(db, group_id, academic_year_id, selected_date):
                    continue
                override = curator_overrides.get((group_id, item.id, selected_date)) if selected_date else None
                if override and override.is_hidden:
                    continue
                slot_label = str(item.time_slot) if item.duration == 1 else f"{item.time_slot}-{item.time_slot + item.duration - 1}"
                group = group_records.get(group_id)
                curator_teacher_id = override.teacher_id if override and override.teacher_id is not None else (item.teacher_id or getattr(group, "curator_teacher_id", None))
                curator_room = override.room_name if override and override.room_name is not None else (item.room_name or getattr(group, "curator_room_name", None))
                hour_name = "Информационный час" if item.hour_type == "information" else "Кураторский час"
                rows_by_group.setdefault(group_id, []).append((
                    item.time_slot,
                    1,
                    [str(group_numbers.get(group_id, group_id)), slot_label, hour_name, curator_room or "-", teachers.get(curator_teacher_id, "Куратор не указан")],
                    True,
                ))
                occupied_slots[group_id].update(range(item.time_slot, item.time_slot + item.duration))

        if grid:
            groups_with_grid = set(rows_by_group)
            if grid.group_id in group_records:
                groups_with_grid.add(grid.group_id)
            elif not groups_with_grid:
                groups_with_grid.update(group_records)
            for group_id in groups_with_grid:
                if group_id not in rows_by_group and (
                    (selected_day == 6 and not group_records[group_id].has_saturday)
                    or not group_has_classes_on_date(db, group_id, academic_year_id, selected_date)
                ):
                    continue
                used = occupied_slots[group_id]
                last_slot = max(grid.slots_for(actual_week, group_id), max(used, default=0))
                group_rows = rows_by_group.setdefault(group_id, [])
                for slot in range(1, last_slot + 1):
                    if slot not in used:
                        group_rows.append((slot, 0, ["", str(slot), "", "", ""], False))

        rows = [["№ группы", "№ урока", "Предмет", "Кабинет", "Преподаватель"]]
        group_spans = []
        curator_rows = []
        ordered_groups = sorted(rows_by_group, key=lambda group_id: (int(group_numbers.get(group_id, group_id)), int(group_id)))
        for group_index, group_id in enumerate(ordered_groups):
            group_rows = sorted(rows_by_group[group_id], key=lambda item: (item[0], item[1]))
            # Keep each merged cell short enough to move it to the next page.
            rows_per_span = DEFAULT_GRID_SLOTS if grid else len(group_rows)
            for row_index, (slot, kind, row, is_curator) in enumerate(group_rows):
                if row_index % rows_per_span == 0:
                    span_end = len(rows) + min(rows_per_span, len(group_rows) - row_index) - 1
                    group_spans.append((group_index, len(rows), span_end, row_index == 0))
                    row[0] = str(group_numbers.get(group_id, group_id))
                else:
                    row[0] = ""
                rows.append(row)
                if is_curator:
                    curator_rows.append(len(rows) - 1)

        subject_width = max([stringWidth(str(entry.subject_name or "Предмет"), "ScheduleFont", 8) + 10 * mm for entry in day_entries] or [45 * mm])
        subject_width = min(max(subject_width, 45 * mm), 125 * mm)
        room_width = max([stringWidth(str(row[3]), "ScheduleFont", 8) + 10 * mm for row in rows[1:]] or [27 * mm])
        room_width = min(max(room_width, 27 * mm), 45 * mm)
        for row in rows[1:]:
            row[2] = fit_pdf_cell(row[2], subject_width - 14)
            row[3] = fit_pdf_cell(row[3], room_width - 14)
        table = Table(rows, colWidths=[23 * mm, 20 * mm, subject_width, room_width, 52 * mm], repeatRows=1, hAlign="CENTER")
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, -1), "ScheduleFont"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        for group_index, start_row, end_row, starts_group in group_spans:
            style.append(("SPAN", (0, start_row), (0, end_row)))
            if group_index and starts_group:
                style.append(("LINEABOVE", (0, start_row), (-1, start_row), 0.35, colors.black))
            style.append(("FONTNAME", (0, start_row), (0, start_row), "ScheduleFont-Bold"))
            style.append(("FONTSIZE", (0, start_row), (0, start_row), 10))
            style.append(("BACKGROUND", (0, start_row), (0, end_row), colors.HexColor("#e8f3f1") if group_index % 2 == 0 else colors.HexColor("#eef2f7")))
            style.append(("TEXTCOLOR", (0, start_row), (0, start_row), colors.HexColor("#0f766e")))
        for row in curator_rows:
            # Не перекрываем цельный фон объединённой ячейки группы.
            style.append(("BACKGROUND", (1, row), (-1, row), colors.HexColor("#fff7ed")))
            style.append(("TEXTCOLOR", (2, row), (2, row), colors.HexColor("#b45309")))
        table.setStyle(TableStyle(style))
        story.append(table)
        if index < len(render_days) - 1:
            story.append(PageBreak())

    document.build(story)
    buffer.seek(0)
    return buffer


def teacher_slots_table(rows_by_teacher, teachers, lesson_slots):
    rows = [["Преподаватель"] + [str(slot) for slot in lesson_slots]]
    ordered_teachers = sorted(rows_by_teacher, key=lambda teacher_id: teachers.get(teacher_id, "").casefold())
    cell_style = ParagraphStyle("TeachersGridCell", fontName="ScheduleFont", fontSize=6.4, leading=7.4, alignment=1, textColor=colors.HexColor("#0f172a"))
    name_style = ParagraphStyle("TeacherName", parent=cell_style, fontName="ScheduleFont-Bold", fontSize=7.3, leading=8.5, textColor=colors.HexColor("#0f766e"))
    for teacher_id in ordered_teachers:
        name = escape(teachers.get(teacher_id, f"Преподаватель {teacher_id}"))
        assignments_by_slot = [rows_by_teacher[teacher_id].get(slot, []) for slot in lesson_slots]
        row_count = max(1, max(map(len, assignments_by_slot), default=0))
        for index in range(row_count):
            row = [Paragraph(name, name_style)]
            for assignments in assignments_by_slot:
                if index >= len(assignments):
                    row.append("")
                    continue
                subject, group, room = map(str, assignments[index])
                label = f"{escape(subject)}<br/><font size=5.7>Гр. {escape(group)} · каб. {escape(room)}</font>"
                row.append(Paragraph(label, cell_style))
            rows.append(row)

    page_width = landscape(A4)[0] - 16 * mm
    teacher_width = min(48 * mm, max(36 * mm, page_width * 0.18))
    slot_width = (page_width - teacher_width) / len(lesson_slots)
    table = Table(rows, colWidths=[teacher_width] + [slot_width] * len(lesson_slots), repeatRows=1, splitInRow=1, hAlign="CENTER")
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, -1), "ScheduleFont"),
        ("FONTSIZE", (0, 0), (-1, 0), 7),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    for row_index in range(1, len(rows)):
        style.append(("BACKGROUND", (0, row_index), (0, row_index), colors.HexColor("#e8f3f1") if row_index % 2 else colors.HexColor("#eef2f7")))
    table.setStyle(TableStyle(style))
    return table


def build_teachers_schedule_pdf(db: Session, week_number: int, day: Optional[int] = None, schedule_date: Optional[date] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, *, grid: PdfGrid | None = None):
    PdfService.register_schedule_fonts()
    group_records = {group.id: group for group in db.query(models.Group).all()}
    groups = {group_id: group.number for group_id, group in group_records.items()}
    teachers = {teacher.id: teacher.name for teacher in db.query(models.Teacher).all()}
    year = db.query(models.AcademicYear).filter_by(id=academic_year_id).first() if academic_year_id else db.query(models.AcademicYear).filter_by(is_active=True).first()
    academic_year_id = year.id if year else academic_year_id
    curator_hours = db.query(models.CuratorHour).filter(models.CuratorHour.is_active.is_(True), common_curator_hour_filter()).all()
    curator_overrides = {
        (item.group_id, item.curator_hour_id, item.schedule_date): item
        for item in db.query(models.GroupCuratorHourOverride).all()
    }
    query = timetable_entries(db, year, academic_year_id, week_number, day, start_date, end_date)
    entries = query.order_by(models.ScheduleEntry.day_of_week, models.ScheduleEntry.time_slot).all()
    entries_by_day = timetable_entries_by_day(entries, year, by_date=bool(start_date and end_date))
    available_days = {entry.day_of_week for entry in entries}
    available_days.update(item.day_of_week for item in curator_hours)
    if grid and grid.group_id in group_records and not day and not (start_date and end_date):
        available_days.update(range(1, 7 if group_records[grid.group_id].has_saturday else 6))
    if start_date and end_date:
        range_dates, cursor = [], start_date
        while cursor <= end_date:
            if cursor.isoweekday() <= 6: range_dates.append((cursor.isoweekday(), cursor))
            cursor += timedelta(days=1)
        render_days = range_dates
    else:
        render_days = [(item, None) for item in ([day] if day else sorted(available_days) or list(range(1, 6)))]
    day_names = ["ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ", "ПЯТНИЦА", "СУББОТА"]
    buffer = io.BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=8 * mm, rightMargin=8 * mm, topMargin=9 * mm, bottomMargin=9 * mm)
    title = ParagraphStyle("TeachersPdfTitle", fontName="ScheduleFont", fontSize=16, leading=19, alignment=1, textColor=colors.HexColor("#0f172a"), spaceAfter=2)
    subtitle = ParagraphStyle("TeachersPdfSubtitle", fontName="ScheduleFont", fontSize=11, leading=14, alignment=1, textColor=colors.HexColor("#475569"), spaceAfter=2)
    story = []

    for index, (selected_day, range_selected_date) in enumerate(render_days):
        selected_date = range_selected_date or (schedule_date if day == selected_day and schedule_date else (
            year.start_date - timedelta(days=year.start_date.isoweekday() - 1) + timedelta(days=(week_number - 1) * 7 + selected_day - 1)
            if year else None
        ))
        actual_week = calendar_week_for_date(year.start_date, selected_date) if year and selected_date else week_number
        date_line = f"ДАТА: {selected_date.strftime('%d.%m.%Y')}" if selected_date else ""
        story.extend([
            Paragraph("РАСПИСАНИЕ ПРЕПОДАВАТЕЛЕЙ", title),
            Paragraph(date_line, subtitle) if date_line else Spacer(1, 1 * mm),
            Paragraph(f"{day_names[selected_day - 1]}  •  НЕДЕЛЯ {actual_week}", subtitle),
            Spacer(1, 3 * mm),
        ])
        # Timetable grid: teachers form the rows, lesson numbers form the columns.
        # Paragraphs deliberately wrap full subject names instead of abbreviating them.
        rows_by_teacher = defaultdict(lambda: defaultdict(list))
        day_entries = entries_by_day[range_selected_date or selected_day]
        for entry in day_entries:
            if not group_has_classes_on_date(db, entry.group_id, academic_year_id, selected_date):
                continue
            assignment = (
                entry.subject_name or "—", groups.get(entry.group_id, entry.group_id),
                " / ".join(entry_room_names(entry)) or "—",
            )
            for teacher_id in {entry.teacher_id, entry.teacher2_id} - {None}:
                rows_by_teacher[teacher_id][entry.time_slot].append(assignment)
        for item in (item for item in curator_hours if item.day_of_week == selected_day):
            target_groups = [item.group_id] if item.group_id not in (0, None) else list(groups)
            for group_id in target_groups:
                if not group_has_classes_on_date(db, group_id, academic_year_id, selected_date):
                    continue
                override = curator_overrides.get((group_id, item.id, selected_date)) if selected_date else None
                if override and override.is_hidden:
                    continue
                group = group_records.get(group_id)
                curator_teacher_id = override.teacher_id if override and override.teacher_id is not None else (item.teacher_id or getattr(group, "curator_teacher_id", None))
                curator_room = override.room_name if override and override.room_name is not None else (item.room_name or getattr(group, "curator_room_name", None))
                if not curator_teacher_id:
                    continue
                assignment = (
                    "Информационный час" if item.hour_type == "information" else "Кураторский час",
                    groups.get(group_id, group_id), curator_room or "—",
                )
                for slot in range(item.time_slot, item.time_slot + item.duration):
                    rows_by_teacher[curator_teacher_id][slot].append(assignment)

        if grid:
            last_slot = max(grid.slots_for(actual_week), max((max(slots) for slots in rows_by_teacher.values()), default=0))
        else:
            last_slot = max(
                [entry.time_slot for entry in day_entries]
                + [item.time_slot + item.duration - 1 for item in curator_hours if item.day_of_week == selected_day]
                + [DEFAULT_GRID_SLOTS]
            )
        for first_slot in range(1, last_slot + 1, DEFAULT_GRID_SLOTS):
            if first_slot > 1:
                story.append(Spacer(1, 5 * mm))
            lesson_slots = range(first_slot, min(first_slot + DEFAULT_GRID_SLOTS, last_slot + 1))
            story.append(teacher_slots_table(rows_by_teacher, teachers, lesson_slots))
        if index < len(render_days) - 1:
            story.append(PageBreak())
    document.build(story)
    buffer.seek(0)
    return buffer
