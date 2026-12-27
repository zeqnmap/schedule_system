"""Resolve recurring common and individual curator hours for timetable exports."""

from collections import defaultdict
from typing import NamedTuple

from sqlalchemy import or_

from .. import models
from ..data_access import common_curator_hour_filter, group_has_classes_on_date


class CuratorOccurrence(NamedTuple):
    slots: tuple[int, ...]
    subject: str
    teacher_id: int | None
    room: str | None


class CuratorSchedule:
    def __init__(self, db, group_ids=None, start=None, end=None):
        hour = models.CuratorHour
        hours = db.query(hour).filter(hour.is_active.is_(True), hour.day_of_week.between(1, 6)).order_by(hour.id)
        if group_ids is not None:
            hours = hours.filter(or_(common_curator_hour_filter(), hour.group_id.in_(group_ids)))
        self.hours = defaultdict(list)
        self.weekdays = set()
        for item in hours:
            self.weekdays.add(item.day_of_week)
            self.hours[item.group_id or None, item.day_of_week].append(item)

        override = models.GroupCuratorHourOverride
        overrides = db.query(override)
        if group_ids is not None:
            overrides = overrides.filter(override.group_id.in_(group_ids))
        if start is not None and end is not None:
            overrides = overrides.filter(override.schedule_date.between(start, end))
        self.overrides = {
            (item.group_id, item.curator_hour_id, item.schedule_date): item for item in overrides
        }

    def for_group(self, group, weekday, target_date):
        if weekday == 6 and not group.has_saturday:
            return
        individual = self.hours.get((group.id, weekday), ())
        common = self.hours.get((None, weekday), ())
        reserved = set()
        # A group-specific slot replaces the common one for that group.
        for item in (*individual, *common):
            slots = tuple(slot for slot in range(item.time_slot, item.time_slot + item.duration) if slot not in reserved)
            reserved.update(slots)
            change = self.overrides.get((group.id, item.id, target_date))
            if not slots or (change and change.is_hidden):
                continue
            teacher = change.teacher_id if change and change.teacher_id is not None else item.teacher_id or group.curator_teacher_id
            room = change.room_name if change and change.room_name is not None else item.room_name or group.curator_room_name
            subject = "Информационный час" if item.hour_type == "information" else "Кураторский час"
            yield CuratorOccurrence(slots, subject, teacher, room)


def slot_curator_occurrences(db, year_id, target_date, weekday, slot):
    schedule = CuratorSchedule(db, start=target_date, end=target_date)
    if weekday not in schedule.weekdays:
        return
    for group in db.query(models.Group):
        occurrence = next((item for item in schedule.for_group(group, weekday, target_date) if slot in item.slots), None)
        if occurrence and group_has_classes_on_date(db, group.id, year_id, target_date):
            yield group.id, occurrence
