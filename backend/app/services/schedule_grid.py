"""Shared lookup of the configured timetable size."""

from sqlalchemy.orm import Session

from ..models import ScheduleGridSettings
from ..schedule_slots import DEFAULT_GRID_SLOTS


def get_default_grid_slots(db: Session) -> int:
    settings = db.get(ScheduleGridSettings, 1)
    return settings.default_slots if settings else DEFAULT_GRID_SLOTS
