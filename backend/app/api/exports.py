"""PDF download endpoints for schedules and hours statements."""

from datetime import date, timedelta
from typing import Annotated, Literal, Optional
from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from .. import database, models
from ..schedule_slots import MAX_GRID_SLOTS
from ..security import require_user
from ..services.hours_pdf import build_hours_statement_pdf, build_teacher_hours_statement_pdf
from ..services.schedule_grid import get_default_grid_slots
from ..services.schedule_pdf import PdfGrid, build_schedule_pdf, build_teachers_schedule_pdf
from ..services.semester_csv import csv_timetable, write_timetable_csv
from ..services.semester_pdf import build_semester_pdf
from ..services.semester_schedule import (
    Level, build_semester_schedules, term_groups,
)

router = APIRouter()


def pdf_grid(
    db: Session = Depends(database.get_db),
    grid_slots: Annotated[int | None, Query(ge=1, le=MAX_GRID_SLOTS)] = None,
    grid_week_number: Annotated[int | None, Query(ge=1, le=53)] = None,
    grid_group_id: Annotated[int | None, Query(ge=1)] = None,
) -> PdfGrid:
    return PdfGrid(get_default_grid_slots(db), grid_slots, grid_week_number, grid_group_id)


def statement_academic_year(academic_year_id: int | None = None, db: Session = Depends(database.get_db)) -> int | None:
    if academic_year_id is not None and db.get(models.AcademicYear, academic_year_id) is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    return academic_year_id


@router.get("/export/hours-statement.pdf")
def export_hours_statement_pdf(group_id: int, start_date: date, end_date: date, _: models.User = Depends(require_user), db: Session = Depends(database.get_db), academic_year_id: int | None = Depends(statement_academic_year)):
    filename = f"vedomost_group_{group_id}_{start_date:%d.%m.%Y}_{end_date:%d.%m.%Y}.pdf"
    return StreamingResponse(build_hours_statement_pdf(db, group_id, start_date, end_date, academic_year_id), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/export/teacher-hours-statement.pdf")
def export_teacher_hours_statement_pdf(teacher_id: int, start_date: date, end_date: date, _: models.User = Depends(require_user), db: Session = Depends(database.get_db), academic_year_id: int | None = Depends(statement_academic_year)):
    filename = f"vedomost_teacher_{teacher_id}_{start_date:%d.%m.%Y}_{end_date:%d.%m.%Y}.pdf"
    return StreamingResponse(build_teacher_hours_statement_pdf(db, teacher_id, start_date, end_date, academic_year_id), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def resolved_export_schedule_date(db: Session, week_number: int, day: Optional[int], academic_year_id: Optional[int], fallback: Optional[date]) -> Optional[date]:
    if day is None:
        return fallback
    year = db.query(models.AcademicYear).filter_by(id=academic_year_id).first() if academic_year_id else db.query(models.AcademicYear).filter_by(is_active=True).first()
    if not year:
        return fallback
    first_monday = year.start_date - timedelta(days=year.start_date.isoweekday() - 1)
    return first_monday + timedelta(days=(week_number - 1) * 7 + day - 1)


def schedule_filename(prefix: str, week_number: int, day: int | None, schedule_date: date | None,
                      start_date: date | None, end_date: date | None) -> str:
    if start_date and end_date:
        return f"{prefix}_{start_date:%d.%m.%Y}_{end_date:%d.%m.%Y}"
    date_label = schedule_date.strftime("%d.%m.%Y") if schedule_date else ""
    day_label = f"_day_{day}" if day else ""
    return f"{prefix}_week_{week_number}_{date_label}{day_label}"


@router.get("/export/schedule.pdf")
def export_schedule_pdf(week_number: int = 1, day: Optional[int] = None, schedule_date: Optional[date] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, _: models.User = Depends(require_user), db: Session = Depends(database.get_db), grid: PdfGrid = Depends(pdf_grid)):
    if not (start_date and end_date): schedule_date = resolved_export_schedule_date(db, week_number, day, academic_year_id, schedule_date)
    filename = schedule_filename("schedule", week_number, day, schedule_date, start_date, end_date)
    return StreamingResponse(build_schedule_pdf(db, week_number, day, schedule_date, academic_year_id, start_date, end_date, grid=grid), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'})


@router.get("/export/teachers.pdf")
def export_teachers_schedule_pdf(week_number: int = 1, day: Optional[int] = None, schedule_date: Optional[date] = None, academic_year_id: Optional[int] = None, start_date: Optional[date] = None, end_date: Optional[date] = None, _: models.User = Depends(require_user), db: Session = Depends(database.get_db), grid: PdfGrid = Depends(pdf_grid)):
    if not (start_date and end_date): schedule_date = resolved_export_schedule_date(db, week_number, day, academic_year_id, schedule_date)
    filename = schedule_filename("teachers_schedule", week_number, day, schedule_date, start_date, end_date)
    return StreamingResponse(build_teachers_schedule_pdf(db, week_number, day, schedule_date, academic_year_id, start_date, end_date, grid=grid), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'})


@router.get("/export/semester-options")
def semester_options(academic_year_id: int, _: models.User = Depends(require_user),
                     db: Session = Depends(database.get_db)):
    year = semester_year(db, academic_year_id)
    terms = term_groups(db, year.id)
    numbers = sorted({term.group.number for term in terms})
    periods = {}
    for term in terms:
        period = periods.setdefault(term.term_number, {"start": term.start_date, "end": term.end_date})
        period["start"] = min(period["start"], term.start_date)
        period["end"] = max(period["end"], term.end_date)
    return dict(groups=numbers, periods=periods)


def semester_year(db, academic_year_id):
    year = db.get(models.AcademicYear, academic_year_id)
    if year is None:
        raise HTTPException(404, "Учебный год не найден")
    return year


class SemesterSource(BaseModel):
    csv_text: str = Field(max_length=5_000_000)


@router.post("/export/semester-source")
def semester_source(source: SemesterSource, _: models.User = Depends(require_user)):
    with csv_timetable(source.csv_text) as (_, year, groups):
        return dict(groups=groups, start=year.start_date, end=year.end_date)


class SemesterExport(BaseModel):
    academic_year_id: int | None = None
    csv_text: str | None = Field(default=None, max_length=5_000_000)
    level: Level = "sso"
    levels: dict[int, Level] = Field(default_factory=dict)
    start_date: date
    end_date: date
    groups: list[int] = Field(min_length=1)
    practice: dict[int, set[Annotated[int, Field(ge=0, le=6)]]] = Field(default_factory=dict)
    paper: Literal["auto", "a3-landscape", "a3-portrait", "a4-landscape"] = "auto"
    columns: int = Field(default=6, ge=1, le=6)
    organization: str = Field(default="", max_length=120)


def semester_data(settings: SemesterExport, db: Session):
    def reports_for(source, year):
        by_level = {
            level: [number for number in settings.groups if settings.levels.get(number, settings.level) == level]
            for level in ("sso", "pto")
        }
        reports = [
            report for level, groups in by_level.items() if groups
            for report in build_semester_schedules(
                source, year, level, settings.start_date, settings.end_date,
                groups, settings.practice, allow_empty=True,
            )
        ]
        if not reports:
            raise HTTPException(404, "В выбранном диапазоне нет учебных дней у выбранных групп")
        return reports

    if settings.csv_text is not None:
        with csv_timetable(settings.csv_text) as (source_db, year, _):
            reports = reports_for(source_db, year)
            for report in reports:
                report["term"] = None
            return reports
    return reports_for(db, semester_year(db, settings.academic_year_id))


@router.post("/export/semester-schedule")
def semester_schedule(settings: SemesterExport, _: models.User = Depends(require_user),
                      db: Session = Depends(database.get_db)):
    return semester_data(settings, db)


@router.post("/export/semester-schedule.pdf")
def semester_schedule_pdf(settings: SemesterExport, _: models.User = Depends(require_user),
                          db: Session = Depends(database.get_db)):
    filename = f"schedule_{'all' if len(set(settings.levels.values())) > 1 else settings.level}_{settings.start_date:%Y-%m-%d}_{settings.end_date:%Y-%m-%d}.pdf"
    pdf = build_semester_pdf(semester_data(settings, db), settings.paper, settings.columns, settings.organization)
    return StreamingResponse(pdf, media_type="application/pdf",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})

@router.post("/export/semester-schedule.csv")
def semester_schedule_csv(settings: SemesterExport, _: models.User = Depends(require_user),
                          db: Session = Depends(database.get_db)):
    args = (settings.start_date, settings.end_date, settings.groups)
    if settings.csv_text is None:
        content = write_timetable_csv(db, semester_year(db, settings.academic_year_id), *args)
    else:
        with csv_timetable(settings.csv_text) as (source, year, _):
            content = write_timetable_csv(source, year, *args)
    filename = f"schedule_{settings.start_date:%Y-%m-%d}_{settings.end_date:%Y-%m-%d}.csv"
    return Response(content, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})
