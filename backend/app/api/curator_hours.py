"""Curator hours and group-specific overrides."""

from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from .. import database, models, schemas
from ..data_access import common_curator_hour_filter, group_has_classes_on_date
from ..security import require_admin, require_user
from ..services.academic_calendar import calendar_week_for_date, ensure_week_editable
from ..services.schedule_entries import is_teacher_on_date_vacation, teacher_works_on_day
from ..services.schedule_validation import entry_room_names
from ..services.year_catalog import year_resource_ids

router = APIRouter()


def validate_curator_override_conflicts(
    db: Session,
    group_id: int,
    hour: models.CuratorHour,
    academic_year_id: int,
    schedule_date: date,
    teacher_id: Optional[int],
    room_name: Optional[str],
    is_hidden: bool,
):
    """Check the effective curator slot against lessons and every other curator slot."""
    if is_hidden:
        return
    if teacher_id:
        teacher = db.query(models.Teacher).filter_by(id=teacher_id).first()
        if not teacher:
            raise HTTPException(status_code=404, detail="Преподаватель не найден")
        if not teacher_works_on_day(teacher, schedule_date.isoweekday()):
            raise HTTPException(status_code=409, detail="Преподаватель не работает в выбранный день")
        if is_teacher_on_date_vacation(teacher_id, academic_year_id, schedule_date, db):
            raise HTTPException(status_code=409, detail="Преподаватель находится в отпуске в выбранную дату")

    overrides = {
        (item.group_id, item.curator_hour_id): item
        for item in db.query(models.GroupCuratorHourOverride).filter_by(schedule_date=schedule_date).all()
    }
    all_group_ids = db.query(models.Group.id).filter(
        models.Group.id.in_(year_resource_ids("groups", academic_year_id))
    ).all()
    all_group_ids = [group_id for group_id, in all_group_ids]
    normalized_room = room_name.strip() if room_name else None

    for offset in range(hour.duration):
        slot = hour.time_slot + offset
        entries = db.query(models.ScheduleEntry).filter(
            models.ScheduleEntry.academic_year_id == academic_year_id,
            models.ScheduleEntry.schedule_date == schedule_date,
            models.ScheduleEntry.time_slot == slot,
        ).all()
        if teacher_id and any(teacher_id in {entry.teacher_id, entry.teacher2_id} for entry in entries):
            raise HTTPException(status_code=409, detail="Преподаватель уже занят в этот день и урок")
        if normalized_room and normalized_room != "Без кабинета" and any(normalized_room in entry_room_names(entry) for entry in entries):
            raise HTTPException(status_code=409, detail="Кабинет уже занят в этот день и урок")

        same_time_hours = db.query(models.CuratorHour).filter(
            models.CuratorHour.is_active.is_(True),
            models.CuratorHour.day_of_week == schedule_date.isoweekday(),
            models.CuratorHour.time_slot <= slot,
            models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
        ).all()
        for other_hour in same_time_hours:
            target_group_ids = all_group_ids if not other_hour.group_id else [other_hour.group_id]
            for other_group_id in target_group_ids:
                if other_hour.id == hour.id and other_group_id == group_id:
                    continue
                if not group_has_classes_on_date(db, other_group_id, academic_year_id, schedule_date):
                    continue
                override = overrides.get((other_group_id, other_hour.id))
                if override and override.is_hidden:
                    continue
                other_group = db.query(models.Group).filter_by(id=other_group_id).first()
                other_teacher_id = override.teacher_id if override and override.teacher_id is not None else (other_hour.teacher_id or other_group.curator_teacher_id)
                other_room = override.room_name if override and override.room_name is not None else (other_hour.room_name or other_group.curator_room_name)
                if teacher_id and teacher_id == other_teacher_id:
                    raise HTTPException(status_code=409, detail="Этот преподаватель уже занят кураторским или информационным часом")
                if normalized_room and normalized_room != "Без кабинета" and other_room and normalized_room == other_room.strip():
                    raise HTTPException(status_code=409, detail="Этот кабинет уже занят кураторским или информационным часом")


@router.get("/curator-hours/", response_model=List[schemas.CuratorHourOut])
def read_curator_hours(_: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    return db.query(models.CuratorHour).filter(models.CuratorHour.is_active.is_(True), common_curator_hour_filter()).order_by(models.CuratorHour.day_of_week, models.CuratorHour.time_slot).all()


@router.get("/group-curator-hour-overrides/", response_model=List[schemas.GroupCuratorHourOverrideOut])
def read_group_curator_hour_overrides(group_id: int, _: models.User = Depends(require_user), db: Session = Depends(database.get_db)):
    return db.query(models.GroupCuratorHourOverride).filter_by(group_id=group_id).all()


@router.put("/group-curator-hour-overrides/{group_id}/{curator_hour_id}", response_model=schemas.GroupCuratorHourOverrideOut)
def save_group_curator_hour_override(
    group_id: int, curator_hour_id: int, data: schemas.GroupCuratorHourOverrideCreate,
    academic_year_id: Optional[int] = None, _: models.User = Depends(require_admin),
    db: Session = Depends(database.get_db),
):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    group = db.query(models.Group).filter_by(id=group_id).first()
    hour = db.query(models.CuratorHour).filter(
        models.CuratorHour.id == curator_hour_id,
        models.CuratorHour.is_active.is_(True),
        common_curator_hour_filter(),
    ).first()
    if not group or not hour:
        raise HTTPException(status_code=404, detail="Группа или общий час не найдены")
    if data.schedule_date.isoweekday() != hour.day_of_week:
        raise HTTPException(status_code=400, detail="Дата не соответствует дню этого часа")
    room_name = (data.room_name or "").strip() or None
    terms = db.query(models.GroupTerm).filter(
        models.GroupTerm.group_id == group_id,
        models.GroupTerm.start_date <= data.schedule_date,
        models.GroupTerm.end_date >= data.schedule_date,
        models.GroupTerm.is_active.is_(True),
    )
    if academic_year_id is not None:
        terms = terms.filter(models.GroupTerm.academic_year_id == academic_year_id)
    term = terms.first()
    if not term:
        raise HTTPException(status_code=409, detail="Дата находится вне семестра группы")
    ensure_week_editable(group_id, calendar_week_for_date(
        db.query(models.AcademicYear).filter_by(id=term.academic_year_id).one().start_date, data.schedule_date
    ), term.academic_year_id, db)
    if data.teacher_id is not None and not db.query(models.Teacher.id).filter(
        models.Teacher.id == data.teacher_id,
        models.Teacher.id.in_(year_resource_ids("teachers", term.academic_year_id)),
    ).first():
        raise HTTPException(status_code=409, detail="Сначала добавьте преподавателя в учебный год")
    if room_name and room_name != "Без кабинета" and not db.query(models.Room.id).filter(
        models.Room.name == room_name,
        models.Room.id.in_(year_resource_ids("rooms", term.academic_year_id)),
    ).first():
        raise HTTPException(status_code=409, detail="Сначала добавьте кабинет в учебный год")
    validate_curator_override_conflicts(
        db, group_id, hour, term.academic_year_id, data.schedule_date,
        data.teacher_id, room_name, data.is_hidden,
    )
    item = db.query(models.GroupCuratorHourOverride).filter_by(
        group_id=group_id, curator_hour_id=curator_hour_id, schedule_date=data.schedule_date
    ).first()
    if not item:
        item = models.GroupCuratorHourOverride(group_id=group_id, curator_hour_id=curator_hour_id, schedule_date=data.schedule_date)
        db.add(item)
    item.teacher_id = data.teacher_id
    item.room_name = room_name
    item.is_hidden = data.is_hidden
    db.commit(); db.refresh(item)
    return item


@router.post("/curator-hours/{curator_hour_id}/hide-for-all")
def hide_curator_hour_for_all_groups(curator_hour_id: int, schedule_date: date, academic_year_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    """Hide one occurrence of a common curator hour for every group."""
    hour = db.query(models.CuratorHour).filter(
        models.CuratorHour.id == curator_hour_id,
        models.CuratorHour.is_active.is_(True),
        common_curator_hour_filter(),
    ).first()
    if not hour:
        raise HTTPException(status_code=404, detail="Общий кураторский час не найден")
    if schedule_date.isoweekday() != hour.day_of_week:
        raise HTTPException(status_code=400, detail="Дата не соответствует дню этого часа")

    year = db.query(models.AcademicYear).filter_by(id=academic_year_id).first()
    if not year:
        raise HTTPException(status_code=404, detail="Учебный год не найден")
    if not year.start_date <= schedule_date <= year.end_date:
        raise HTTPException(status_code=400, detail="Дата находится вне учебного года")
    year_groups = db.query(models.Group.id).filter(models.Group.id.in_(year_resource_ids("groups", year.id))).all()
    group_ids = [
        group_id for group_id, in year_groups
        if group_has_classes_on_date(db, group_id, year.id, schedule_date)
    ]
    week_number = calendar_week_for_date(year.start_date, schedule_date)
    for group_id in group_ids:
        ensure_week_editable(group_id, week_number, academic_year_id, db)
    overrides = {
        item.group_id: item
        for item in db.query(models.GroupCuratorHourOverride).filter_by(
            curator_hour_id=curator_hour_id, schedule_date=schedule_date
        ).all()
    }
    for group_id in group_ids:
        item = overrides.get(group_id)
        if not item:
            item = models.GroupCuratorHourOverride(
                group_id=group_id,
                curator_hour_id=curator_hour_id,
                schedule_date=schedule_date,
            )
            db.add(item)
        item.is_hidden = True
    db.commit()
    return {"ok": True, "hidden_for_groups": len(group_ids)}


def _validate_slot(data: schemas.CuratorHourCreate) -> None:
    if not 1 <= data.day_of_week <= 6 or not 1 <= data.time_slot <= 12 or data.duration not in (1, 2):
        raise HTTPException(status_code=400, detail="Выберите корректный день, урок и длительность 1 или 2 урока")
    if data.duration == 2 and data.time_slot == 12:
        raise HTTPException(status_code=400, detail="Для двух уроков нужен не последний слот")
    if data.hour_type not in {"curator", "information"}:
        raise HTTPException(status_code=400, detail="Неизвестный тип часа")


@router.put("/curator-hours/common", response_model=List[schemas.CuratorHourOut])
def save_common_hours(
    slots: list[schemas.CuratorHourCreate] = Body(min_length=1, max_length=2),
    _: models.User = Depends(require_admin), db: Session = Depends(database.get_db),
):
    def slot_key(slot):
        return slot.day_of_week, slot.time_slot, slot.duration, slot.hour_type

    occupied = set()
    for slot in slots:
        _validate_slot(slot)
        if slot.group_id or slot.teacher_id is not None or slot.room_name:
            raise HTTPException(status_code=400, detail="Общий час задаёт только день, урок, длительность и тип")
        positions = {(slot.day_of_week, time_slot) for time_slot in range(slot.time_slot, slot.time_slot + slot.duration)}
        if occupied.intersection(positions):
            raise HTTPException(status_code=409, detail="Общие часы не должны пересекаться")
        occupied.update(positions)

    db.connection().execute(text("BEGIN IMMEDIATE"))
    remaining = db.query(models.CuratorHour).filter(
        common_curator_hour_filter(), models.CuratorHour.is_active.is_(True)
    ).order_by(models.CuratorHour.id).all()
    result = []
    for slot in slots:
        previous = next((item for item in remaining if slot_key(item) == slot_key(slot)), None)
        if previous is not None:
            remaining.remove(previous)
            result.append(previous)
        else:
            item = models.CuratorHour(day_of_week=slot.day_of_week, time_slot=slot.time_slot,
                                      duration=slot.duration, hour_type=slot.hour_type)
            db.add(item)
            result.append(item)

    override = models.GroupCuratorHourOverride
    if remaining and db.query(override.id).filter(override.curator_hour_id.in_([item.id for item in remaining])).first():
        raise HTTPException(status_code=409, detail="Для изменяемого общего часа сохранены изменения по группам")
    for item in remaining:
        db.delete(item)
    db.commit()
    return result


@router.post("/curator-hours/", response_model=schemas.CuratorHourOut)
def create_curator_hour(data: schemas.CuratorHourCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    _validate_slot(data)
    group_id = data.group_id or None
    is_common = group_id is None
    if not is_common and not db.query(models.Group).filter_by(id=group_id).first():
        raise HTTPException(status_code=404, detail="Группа не найдена")
    if not is_common and data.teacher_id is None:
        raise HTTPException(status_code=400, detail="Для группового кураторского часа выберите куратора")
    if not is_common and not (data.room_name or "").strip():
        raise HTTPException(status_code=400, detail="Для группового кураторского часа выберите кабинет")
    for slot in range(data.time_slot, data.time_slot + data.duration):
        exists = db.query(models.CuratorHour).filter(
            common_curator_hour_filter() if is_common else or_(common_curator_hour_filter(), models.CuratorHour.group_id == group_id),
            models.CuratorHour.day_of_week == data.day_of_week,
            models.CuratorHour.is_active.is_(True),
            models.CuratorHour.time_slot <= slot,
            models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
        ).first()
        if exists:
            raise HTTPException(status_code=409, detail="Этот слот уже занят кураторским часом")
        if not is_common:
            same_time = db.query(models.CuratorHour).filter(
                models.CuratorHour.group_id != group_id,
                models.CuratorHour.group_id.is_not(None),
                models.CuratorHour.day_of_week == data.day_of_week,
                models.CuratorHour.time_slot <= slot,
                models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
                models.CuratorHour.is_active.is_(True),
            ).all()
            if any(item.teacher_id == data.teacher_id for item in same_time):
                raise HTTPException(status_code=409, detail="Этот куратор уже занят в это время")
            if any(item.room_name and data.room_name and item.room_name.strip() == data.room_name.strip() for item in same_time):
                raise HTTPException(status_code=409, detail="Этот кабинет уже занят кураторским часом")
    payload = data.model_dump(exclude={"group_id"})
    if payload.get("room_name"):
        payload["room_name"] = payload["room_name"].strip()
    item = models.CuratorHour(**payload, group_id=group_id)
    db.add(item); db.commit(); db.refresh(item)
    return item


@router.put("/curator-hours/{item_id}", response_model=schemas.CuratorHourOut)
def update_curator_hour(item_id: int, data: schemas.CuratorHourCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    item = db.query(models.CuratorHour).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Кураторский час не найден")
    _validate_slot(data)
    group_id = (data.group_id if data.group_id is not None else item.group_id) or None
    is_common = group_id is None
    if not is_common and (data.teacher_id is None or not (data.room_name or "").strip()):
        raise HTTPException(status_code=400, detail="Для группового кураторского часа выберите куратора и кабинет")
    for slot in range(data.time_slot, data.time_slot + data.duration):
        exists = db.query(models.CuratorHour).filter(
            models.CuratorHour.id != item_id,
            common_curator_hour_filter() if is_common else or_(common_curator_hour_filter(), models.CuratorHour.group_id == group_id),
            models.CuratorHour.day_of_week == data.day_of_week,
            models.CuratorHour.is_active.is_(True),
            models.CuratorHour.time_slot <= slot,
            models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
        ).first()
        if exists:
            raise HTTPException(status_code=409, detail="Этот слот уже занят кураторским часом")
        if not is_common:
            same_time = db.query(models.CuratorHour).filter(
                models.CuratorHour.id != item_id,
                models.CuratorHour.group_id.is_not(None),
                models.CuratorHour.day_of_week == data.day_of_week,
                models.CuratorHour.time_slot <= slot,
                models.CuratorHour.time_slot + models.CuratorHour.duration > slot,
                models.CuratorHour.is_active.is_(True),
            ).all()
            if any(other.teacher_id == data.teacher_id for other in same_time):
                raise HTTPException(status_code=409, detail="Этот куратор уже занят в это время")
            if any(other.room_name and data.room_name and other.room_name.strip() == data.room_name.strip() for other in same_time):
                raise HTTPException(status_code=409, detail="Этот кабинет уже занят кураторским часом")
    for key, value in data.model_dump(exclude={"group_id"}).items():
        setattr(item, key, value.strip() if key == "room_name" and value else value)
    item.group_id = group_id
    db.commit(); db.refresh(item)
    return item


@router.delete("/curator-hours/{item_id}")
def delete_curator_hour(item_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    item = db.query(models.CuratorHour).filter_by(id=item_id).first()
    if not item: raise HTTPException(status_code=404, detail="Кураторский час не найден")
    if db.query(models.GroupCuratorHourOverride).filter_by(curator_hour_id=item_id).first():
        raise HTTPException(status_code=409, detail="Для этого часа сохранены изменения по группам")
    db.delete(item); db.commit(); return {"ok": True}
