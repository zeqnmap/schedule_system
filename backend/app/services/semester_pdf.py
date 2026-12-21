"""Printable group-by-weekday grid and dated variations for semester exports."""

from collections import defaultdict, deque
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A3, A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph, Table, TableStyle

from .pdf_service import PdfService
from .semester_schedule import DAY_NAMES

MARGIN = 12 * mm
GRID_LINE = 0.65


def register_display_font(name, paths, fallback):
    path = next((path for path in paths if Path(path).exists()), None)
    if path:
        pdfmetrics.registerFont(TTFont(name, path))
        return name
    return fallback


def semester_serif():
    PdfService.register_schedule_fonts()
    return register_display_font("SemesterSerif", (
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
    ), PdfService.bold_font_name)


def text_style(font, size, leading=None, alignment=0):
    return ParagraphStyle("Semester", fontName=font, fontSize=size, leading=leading or size + 1,
                          alignment=alignment, splitLongWords=True)


def paragraph(text, style):
    return Paragraph(escape(str(text)), style)


def display_room(room):
    return "" if room.casefold() == "без кабинета" else room


def lesson_column(lessons, slots, width, body):
    by_slot = {}
    for lesson in lessons:
        by_slot.setdefault(lesson["slot"], []).append(lesson)

    room_width = min(width * 0.26, max(
        (stringWidth(display_room(lesson["room"]), body.fontName, body.fontSize) + 4
         for lesson in lessons), default=0,
    ))
    number_width = 15
    rows = []
    for slot in slots:
        for index, lesson in enumerate(by_slot.get(slot) or [{}]):
            subject = escape(lesson.get("subject", ""))
            if lesson.get("teacher"):
                subject += "<br/>" + escape(lesson["teacher"])
            rows.append([
                paragraph(slot if index == 0 else "", body),
                Paragraph(subject, body) if subject else "",
                paragraph(display_room(lesson.get("room", "")), body) if room_width else "",
            ])
    return Table(rows, colWidths=(number_width, width - number_width - room_width, room_width), style=TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
    ]))


def day_table(name, cells, slots, width, serif):
    count = len(cells)
    column = width / count
    body = text_style(PdfService.font_name, 8.5, 9.5)
    title = text_style(serif, 10)
    practice = text_style(serif, min(76, column * 0.52), alignment=1)
    rendered = [
        paragraph("ПО", practice) if cell["practice"] else lesson_column(
            [lesson for lesson in cell["lessons"] if lesson["slot"] in slots], slots, column - 12, body,
        )
        for cell in cells
    ]
    formatting = [
        ("SPAN", (0, 0), (-1, 0)), ("GRID", (0, 0), (-1, -1), GRID_LINE, colors.black),
        ("VALIGN", (0, 1), (-1, 1), "TOP"),
    ]
    formatting.extend(("VALIGN", (index, 1), (index, 1), "MIDDLE")
                      for index, cell in enumerate(cells) if cell["practice"])
    return Table([[paragraph(name.upper(), title), *[""] * (count - 1)], rendered],
                 colWidths=[column] * count, style=TableStyle(formatting))


def grid_header(pdf, schedule, numbers, width, height, serif, new_sheet, organization, changes=False):
    y = height - MARGIN
    if new_sheet:
        pdf.setFont(serif, 10)
        for offset, line in enumerate(("СОГЛАСОВАНО", "Профсоюзный комитет", "________________")):
            pdf.drawString(MARGIN, y - offset * 13, line)
        for offset, line in enumerate(("УТВЕРЖДАЮ", "Руководитель", "________________")):
            pdf.drawString(width - MARGIN - 150, y - offset * 13, line)
        y -= 70
    year = schedule["year"].replace("-", "/")
    pdf.setFont(serif, 17)
    pdf.drawCentredString(width / 2, y, "ОТЛИЧИЯ ПО ДАТАМ" if changes else "РАСПИСАНИЕ")
    pdf.setFont(serif, 13)
    pdf.drawCentredString(width / 2, y - 16, f'учебных занятий для учащихся групп {schedule["level"]}')
    period_title = f'на {schedule["term"]}-е полугодие {year} учебного года' if schedule["term"] else "на выбранный период"
    pdf.drawCentredString(width / 2, y - 32, period_title)
    pdf.setFont(PdfService.font_name, 9)
    pdf.drawCentredString(width / 2, y - 47, f'{schedule["start"]:%d.%m.%Y} - {schedule["end"]:%d.%m.%Y}')
    if organization:
        pdf.drawCentredString(width / 2, y - 59, PdfService.fit_cell(organization, width - 2 * MARGIN, font_size=9))
    y -= 68 if organization else 55
    if changes:
        pdf.drawCentredString(width / 2, y - 4, "Изменения действуют в указанные даты. Остальные занятия — по основной сетке.")
        y -= 13
    group_style = text_style(serif, 11, alignment=1)
    detail_style = text_style(PdfService.font_name, 8, alignment=1)
    headers = []
    for number in numbers:
        first, last = schedule["periods"][number]
        cell = [paragraph(f'{number} · {schedule["levels"][number]}', group_style),
                paragraph(f"{first:%d.%m.%y} - {last:%d.%m.%y}", detail_style)]
        frequency = schedule["practice"][number]
        if frequency:
            cell.append(paragraph(f"ПО: {frequency} дн./нед.", detail_style))
        headers.append(cell)
    table_width = width - 2 * MARGIN
    table = Table([headers], colWidths=[table_width / len(numbers)] * len(numbers),
                  style=TableStyle([("GRID", (0, 0), (-1, -1), GRID_LINE, colors.black),
                                    ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    _, block = table.wrap(table_width, height)
    table.drawOn(pdf, MARGIN, y - block)
    return y - block


def finish_page(pdf, width):
    pdf.setFont(PdfService.font_name, 8)
    pdf.drawRightString(width - MARGIN, MARGIN - 13, str(pdf.getPageNumber()))
    pdf.showPage()


def draw_grid(pdf, schedule, numbers, page_size, serif, organization, first_batch):
    width, height = page_size
    table_width = width - 2 * MARGIN
    y = grid_header(pdf, schedule, numbers, width, height, serif, new_sheet=first_batch, organization=organization)
    page_has_rows = False
    for day in schedule["days"]:
        cells = [day["cells"].get(number, {"practice": False, "lessons": []}) for number in numbers]
        slots = max(1, max((lesson["slot"] for cell in cells for lesson in cell["lessons"]), default=0))
        first_slot = 1
        while first_slot <= slots:
            last_slot = slots
            name = day["name"] if first_slot == 1 else f'{day["name"]} (продолжение)'
            table = day_table(name, cells, range(first_slot, last_slot + 1), table_width, serif)
            _, block = table.wrap(table_width, height)
            if y - block < MARGIN and page_has_rows:
                finish_page(pdf, width)
                y = grid_header(pdf, schedule, numbers, width, height, serif, new_sheet=False, organization=organization)
                page_has_rows = False
            while y - block < MARGIN and last_slot > first_slot:
                last_slot -= 1
                table = day_table(name, cells, range(first_slot, last_slot + 1), table_width, serif)
                _, block = table.wrap(table_width, height)
            if y - block < MARGIN:
                raise ValueError("Урок не помещается на странице")
            table.drawOn(pdf, MARGIN, y - block)
            y -= block
            page_has_rows = True
            first_slot = last_slot + 1
    finish_page(pdf, width)


def change_table(change, width, body, label):
    dates = ", ".join(day.strftime("%d.%m.%y") for day in change["dates"])
    lines = [paragraph(dates, label)]
    if change["status"]:
        lines.append(paragraph(change["status"], body))
    if change["cancelled"]:
        slots = ", ".join(str(slot) for slot in change["cancelled"])
        lines.append(paragraph(f"Нет занятий № {slots}", body))
    for lesson in change["lessons"]:
        room = display_room(lesson["room"])
        fields = [field for field in (lesson["subject"], lesson["teacher"], room) if field]
        lines.append(paragraph(f'{lesson["slot"]}. ' + " · ".join(fields), body))
    card = Table([[line] for line in lines], colWidths=[width], repeatRows=1, splitInRow=1,
                 style=TableStyle([
                     ("LEFTPADDING", (0, 0), (-1, -1), 0),
                     ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                     ("TOPPADDING", (0, 0), (-1, -1), 0),
                     ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                     ("BOTTOMPADDING", (0, -1), (-1, -1), 4),
                 ]))
    card.wrap(width, 0)
    return card


def draw_changes(pdf, schedule, numbers, page_size, serif, organization):
    changes_by_cell = defaultdict(list)
    for change in schedule["changes"]:
        if change["group"] in numbers:
            changes_by_cell[change["day"], change["group"]].append(change)
    if not changes_by_cell:
        return

    width, height = page_size
    table_width = width - 2 * MARGIN
    column = table_width / len(numbers)
    inset = 6
    inner_width = column - inset * 2
    body = text_style(PdfService.font_name, 8, 9.5)
    label = text_style(PdfService.bold_font_name, 8, 10)
    title = text_style(serif, 10)

    def start_page():
        return grid_header(pdf, schedule, numbers, width, height, serif, new_sheet=False,
                           organization=organization, changes=True)

    y = start_page()
    for day in DAY_NAMES:
        queues = [
            deque(change_table(change, inner_width, body, label)
                  for change in changes_by_cell[day, number])
            for number in numbers
        ]
        continuation = False
        while any(queues):
            # Leave room for the day caption and at least the date and first line.
            if y - MARGIN < 65:
                finish_page(pdf, width)
                y = start_page()
            name = day + (" (продолжение)" if continuation else "")
            band = Table([[paragraph(name.upper(), title)]], colWidths=[table_width],
                         style=TableStyle([("BOX", (0, 0), (-1, -1), GRID_LINE, colors.black)]))
            _, band_height = band.wrap(table_width, 0)
            content_top = y - band_height
            available = content_top - MARGIN - 2 * inset
            used = []
            for index, queue in enumerate(queues):
                x = MARGIN + index * column + inset
                remaining = available
                while queue:
                    card = queue[0]
                    _, block = card.wrap(inner_width, 0)
                    if block > remaining:
                        if remaining < available:
                            break
                        pieces = card.split(inner_width, remaining)
                        if len(pieces) != 2:
                            break
                        first, queue[0] = pieces
                        _, first_height = first.wrap(inner_width, 0)
                        first.drawOn(pdf, x, content_top - inset - first_height)
                        remaining -= first_height
                        break
                    queue.popleft()
                    card.drawOn(pdf, x, content_top - inset - (available - remaining) - block)
                    remaining -= block
                used.append(available - remaining)

            if max(used) == 0:
                finish_page(pdf, width)
                next_y = start_page()
                if next_y == y:
                    raise ValueError("Отличие не помещается на странице")
                y = next_y
                continue
            band.drawOn(pdf, MARGIN, content_top)
            body_height = max(used) + 2 * inset
            bottom = content_top - body_height
            pdf.setLineWidth(GRID_LINE)
            pdf.rect(MARGIN, bottom, table_width, body_height)
            for index in range(1, len(numbers)):
                x = MARGIN + index * column
                pdf.line(x, bottom, x, content_top)
            y = bottom
            if any(queues):
                finish_page(pdf, width)
                y = start_page()
                continuation = True
    finish_page(pdf, width)


def combine_levels(schedules):
    """Use one column order per term, independently of a group's level."""
    terms = {}
    for report in schedules:
        term = terms.setdefault(report["term"], dict(
            term=report["term"], year=report["year"], start=report["start"], end=report["end"],
            levels={}, periods={}, practice={}, days=defaultdict(dict), changes=[],
        ))
        term["start"] = min(term["start"], report["start"])
        term["end"] = max(term["end"], report["end"])
        term["levels"].update(dict.fromkeys(report["groups"], report["level"]))
        term["periods"].update(report["periods"])
        term["practice"].update(report["practice"])
        term["changes"].extend(report["changes"])
        for day in report["days"]:
            term["days"][day["name"]].update(zip(report["groups"], day["cells"]))

    for term_number in sorted(terms, key=lambda value: value or 0):
        term = terms[term_number]
        term["groups"] = sorted(term["levels"])
        term["level"] = " и ".join(dict.fromkeys(sorted(term["levels"].values(), reverse=True)))
        term["days"] = [dict(name=day, cells=term["days"][day]) for day in DAY_NAMES if day in term["days"]]
        yield term


def build_semester_pdf(schedules, paper, columns, organization):
    serif = semester_serif()
    sizes = {"a3-landscape": landscape(A3), "a3-portrait": A3, "a4-landscape": landscape(A4)}
    levels = set(schedule["level"] for schedule in schedules)
    if paper == "auto":
        paper = "a3-portrait" if "ПТО" in levels else "a3-landscape"
    page_size = sizes[paper]
    buffer = BytesIO()
    pdf = Canvas(buffer, pagesize=page_size, pageCompression=1)
    pdf.setTitle("Расписание учебных занятий — " + " и ".join(sorted(levels, reverse=True)))
    limit = min(columns, max(1, int((page_size[0] - 2 * MARGIN) // 125)))
    for schedule in combine_levels(schedules):
        batches = [schedule["groups"][i:i + limit] for i in range(0, len(schedule["groups"]), limit)]
        term_label = f'{schedule["term"]}-е полугодие' if schedule["term"] else "Выбранный период"
        groups_with_changes = {change["group"] for change in schedule["changes"]}
        for index, numbers in enumerate(batches):
            key = f'grid-{schedule["term"]}-{index}'
            pdf.bookmarkPage(key)
            pdf.addOutlineEntry(f"{term_label} · сетка · {', '.join(map(str, numbers))}", key)
            draw_grid(pdf, schedule, numbers, page_size, serif, organization, first_batch=index == 0)
        for index, numbers in enumerate(batches):
            if not groups_with_changes.intersection(numbers):
                continue
            key = f'changes-{schedule["term"]}-{index}'
            pdf.bookmarkPage(key)
            pdf.addOutlineEntry(f"{term_label} · отличия · {', '.join(map(str, numbers))}", key)
            draw_changes(pdf, schedule, numbers, page_size, serif, organization)
    pdf.save()
    buffer.seek(0)
    return buffer
