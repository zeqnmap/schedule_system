"""Printable group-by-weekday grid and dated variations for semester exports."""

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


def grid_header(pdf, schedule, numbers, width, height, serif, new_sheet, organization):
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
    pdf.drawCentredString(width / 2, y, "РАСПИСАНИЕ")
    pdf.setFont(serif, 13)
    pdf.drawCentredString(width / 2, y - 16, f'учебных занятий для учащихся групп уровня {schedule["level"]}')
    period_title = f'на {schedule["term"]}-е полугодие {year} учебного года' if schedule["term"] else "на выбранный период"
    pdf.drawCentredString(width / 2, y - 32, period_title)
    pdf.setFont(PdfService.font_name, 9)
    pdf.drawCentredString(width / 2, y - 47, f'{schedule["start"]:%d.%m.%Y} - {schedule["end"]:%d.%m.%Y}')
    if organization:
        pdf.drawCentredString(width / 2, y - 59, PdfService.fit_cell(organization, width - 2 * MARGIN, font_size=9))
    y -= 68 if organization else 55
    group_style = text_style(serif, 11, alignment=1)
    detail_style = text_style(PdfService.font_name, 8, alignment=1)
    headers = []
    for number in numbers:
        first, last = schedule["periods"][number]
        cell = [paragraph(number, group_style), paragraph(f"{first:%d.%m.%y} - {last:%d.%m.%y}", detail_style)]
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


def draw_grid(pdf, schedule, page_size, serif, columns, organization):
    width, height = page_size
    pdf.setPageSize(page_size)
    limit = min(columns, max(1, int((width - 2 * MARGIN) // 125)))
    table_width = width - 2 * MARGIN
    for start in range(0, len(schedule["groups"]), limit):
        numbers = schedule["groups"][start:start + limit]
        y = grid_header(pdf, schedule, numbers, width, height, serif, new_sheet=True, organization=organization)
        for day in schedule["days"]:
            cells = day["cells"][start:start + limit]
            slots = max(1, max((lesson["slot"] for cell in cells for lesson in cell["lessons"]), default=0))
            first_slot = 1
            while first_slot <= slots:
                last_slot = slots
                name = day["name"] if first_slot == 1 else f'{day["name"]} (продолжение)'
                table = day_table(name, cells, range(first_slot, last_slot + 1), table_width, serif)
                _, block = table.wrap(table_width, height)
                if y - block < MARGIN:
                    finish_page(pdf, width)
                    y = grid_header(pdf, schedule, numbers, width, height, serif, new_sheet=False, organization=organization)
                while y - block < MARGIN and last_slot > first_slot:
                    last_slot -= 1
                    table = day_table(name, cells, range(first_slot, last_slot + 1), table_width, serif)
                    _, block = table.wrap(table_width, height)
                if y - block < MARGIN:
                    raise ValueError("Урок не помещается на странице")
                table.drawOn(pdf, MARGIN, y - block)
                y -= block
                first_slot = last_slot + 1
        finish_page(pdf, width)


def change_card(change, width, body, label):
    dates = ", ".join(day.strftime("%d.%m.%y") for day in change["dates"])
    lines = [paragraph(f'{change["group"]} · {change["day"]}', label), paragraph(dates, body)]
    if change["status"]:
        lines.append(paragraph(change["status"], label))
    if change["cancelled"]:
        slots = ", ".join(str(slot) for slot in change["cancelled"])
        lines.append(paragraph(f"Нет занятий № {slots}", body))
    for lesson in change["lessons"]:
        room = display_room(lesson["room"])
        fields = [field for field in (lesson["subject"], lesson["teacher"], room) if field]
        lines.append(paragraph(f'{lesson["slot"]}. ' + " · ".join(fields), body))
    card = Table([[line] for line in lines], colWidths=[width], repeatRows=2, splitInRow=1,
                 style=TableStyle([
                     ("BOX", (0, 0), (-1, -1), GRID_LINE, colors.black),
                     ("TOPPADDING", (0, 0), (-1, -1), 0),
                     ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                     ("TOPPADDING", (0, 0), (-1, 0), 4),
                     ("BOTTOMPADDING", (0, -1), (-1, -1), 4),
                 ]))
    return card, card.wrap(width, 0)[1]


def draw_changes(pdf, schedules, page_size, serif):
    width, height = page_size
    pdf.setPageSize(page_size)
    columns = 4 if width > 1000 else 3
    gap = 8
    card_width = (width - 2 * MARGIN - (columns - 1) * gap) / columns
    body = text_style(PdfService.font_name, 8.5, 10)
    label = text_style(PdfService.bold_font_name, 9, 11)
    top = height - MARGIN - 40
    for schedule in schedules:
        if not schedule["changes"]:
            continue
        cards = iter(change_card(change, card_width, body, label) for change in schedule["changes"])
        next_card = next(cards, None)
        while next_card is not None:
            pdf.setFont(serif, 15)
            pdf.drawString(MARGIN, height - MARGIN, "Отличия по датам")
            pdf.setFont(PdfService.font_name, 10)
            pdf.drawString(MARGIN, height - MARGIN - 16,
                           f'{schedule["level"]} · {schedule["start"]:%d.%m.%Y} - {schedule["end"]:%d.%m.%Y}')
            pdf.setFont(PdfService.font_name, 8.5)
            pdf.drawString(MARGIN, height - MARGIN - 29, "Указанные уроки заменяют те же номера в основной сетке.")
            count = 0
            for column in range(columns):
                x = MARGIN + column * (card_width + gap)
                y = top
                while next_card:
                    card, block = next_card
                    if y - block < MARGIN:
                        if y < top:
                            break
                        pieces = card.split(card_width, top - MARGIN)
                        if len(pieces) != 2:
                            break
                        first, remaining = pieces
                        _, first_height = first.wrap(card_width, 0)
                        first.drawOn(pdf, x, y - first_height)
                        next_card = remaining, remaining.wrap(card_width, 0)[1]
                        count += 1
                        break
                    card.drawOn(pdf, x, y - block)
                    y -= block + gap
                    next_card = next(cards, None)
                    count += 1
            if count == 0:
                raise ValueError("Блок отличий не помещается на странице")
            finish_page(pdf, width)


def build_semester_pdf(schedules, paper, columns, organization):
    serif = semester_serif()
    sizes = {"a3-landscape": landscape(A3), "a3-portrait": A3, "a4-landscape": landscape(A4)}
    def page_size(schedule):
        if paper != "auto":
            return sizes[paper]
        return A3 if schedule["level"] == "ПТО" else landscape(A3)

    buffer = BytesIO()
    pdf = Canvas(buffer, pagesize=page_size(schedules[0]), pageCompression=1)
    levels = " и ".join(dict.fromkeys(schedule["level"] for schedule in schedules))
    pdf.setTitle("Расписание учебных занятий — " + levels)
    for schedule in schedules:
        draw_grid(pdf, schedule, page_size(schedule), serif, columns, organization)
    for schedule in schedules:
        draw_changes(pdf, [schedule], page_size(schedule), serif)
    pdf.save()
    buffer.seek(0)
    return buffer
