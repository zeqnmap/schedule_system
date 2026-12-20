"""The shared catalog and the resources available in a particular year."""

from typing import Literal

from fastapi import HTTPException
from sqlalchemy import or_, select, union_all

from .. import models
from ..data_access import in_academic_year

ResourceKind = Literal["groups", "teachers", "rooms", "subjects"]
RESOURCE_MODELS = {
    "groups": models.Group,
    "teachers": models.Teacher,
    "rooms": models.Room,
    "subjects": models.Subject,
}


def require_active_catalog_year(db, year_id: int | None) -> None:
    if year_id is None or db.execute(select(models.AcademicYear.id).where(
        models.AcademicYear.id == year_id, models.AcademicYear.is_active.is_(True),
    )).scalar_one_or_none() is None:
        raise HTTPException(status_code=409, detail="Активный учебный год изменился. Проверьте данные и повторите сохранение.")


def catalog_links(kind: ResourceKind, year_id: int):
    table = models.YEAR_CATALOG_TABLES[kind]
    return select(table.c.resource_id).where(table.c.academic_year_id == year_id)


def referenced_resources(kind: ResourceKind, year_id: int, *, include_archives: bool = True):
    """Keep earlier years usable through their existing calendar and work records."""
    plan, entry = models.CoursePlan, models.ScheduleEntry
    plan_scope = in_academic_year(plan, year_id)
    entry_scope = in_academic_year(entry, year_id)

    if kind == "groups":
        sources = [
            select(models.GroupTerm.group_id).where(models.GroupTerm.academic_year_id == year_id),
            select(models.GroupBreakDay.group_id).where(models.GroupBreakDay.academic_year_id == year_id),
            select(plan.group_id).where(plan_scope),
            select(entry.group_id).where(entry_scope),
        ]
        if include_archives:
            sources.append(select(models.ArchivedWeek.group_id).where(
                models.ArchivedWeek.academic_year_id == year_id, models.ArchivedWeek.is_archived.is_(True),
            ))
        return union_all(*sources)

    if kind == "subjects":
        subject = models.Subject
        names = union_all(
            select(plan.subject_name).where(plan_scope),
            select(entry.subject_name).where(entry_scope),
        )
        return select(subject.id).where(subject.name.in_(names))

    group = models.Group
    curator_hour, curator_override = models.CuratorHour, models.GroupCuratorHourOverride
    year_groups = year_resource_ids("groups", year_id)
    # An occurrence may belong to another year even when the group belongs to both.
    override_in_year = (
        curator_override.group_id.in_(year_groups)
        & select(models.AcademicYear.id).where(
            models.AcademicYear.id == year_id,
            curator_override.schedule_date.between(models.AcademicYear.start_date, models.AcademicYear.end_date),
        ).correlate(curator_override).exists()
    )
    if kind == "teachers":
        return union_all(
            select(plan.teacher_id).where(plan_scope),
            select(plan.teacher2_id).where(plan_scope),
            select(entry.teacher_id).where(entry_scope),
            select(entry.teacher2_id).where(entry_scope),
            select(models.TeacherVacation.teacher_id).where(models.TeacherVacation.academic_year_id == year_id),
            select(group.curator_teacher_id).where(group.id.in_(year_groups)),
            select(curator_hour.teacher_id).where(curator_hour.group_id.in_(year_groups)),
            select(curator_override.teacher_id).where(override_in_year),
        )

    room, teacher = models.Room, models.Teacher
    room_names = union_all(
        select(plan.room_name).where(plan_scope),
        select(plan.room2_name).where(plan_scope),
        select(entry.room_name).where(entry_scope),
        select(entry.room2_name).where(entry_scope),
        select(group.curator_room_name).where(group.id.in_(year_groups)),
        select(curator_hour.room_name).where(curator_hour.group_id.in_(year_groups)),
        select(curator_override.room_name).where(override_in_year),
    )
    assigned_rooms = select(teacher.room_id).where(teacher.id.in_(year_resource_ids("teachers", year_id)))
    return select(room.id).where(or_(room.name.in_(room_names), room.id.in_(assigned_rooms)))


def year_resource_ids(kind: ResourceKind, year_id: int, *, include_archives: bool = True):
    # A compound reference query needs its own SELECT when added to another UNION.
    references = referenced_resources(kind, year_id, include_archives=include_archives).subquery()
    return union_all(catalog_links(kind, year_id), select(references))


def ensure_no_catalog_links(db, kind: ResourceKind, resource_id: int) -> None:
    table = models.YEAR_CATALOG_TABLES[kind]
    if db.execute(select(table.c.resource_id).where(table.c.resource_id == resource_id).limit(1)).first():
        raise HTTPException(status_code=409, detail="Запись добавлена в учебный год. Сначала уберите её из состава года.")
