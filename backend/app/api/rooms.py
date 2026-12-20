"""Classroom inventory and scheduling capacity."""

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from .. import database, models, schemas
from ..security import require_admin
from ..services.year_catalog import ensure_no_catalog_links, year_resource_ids

router = APIRouter()


@router.post("/rooms/", response_model=schemas.RoomOut)
def create_room(room: schemas.RoomCreate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db_room = models.Room(**room.model_dump())
    db.add(db_room)
    db.commit()
    db.refresh(db_room)
    return db_room


@router.get("/rooms/", response_model=List[schemas.RoomOut])
def read_rooms(skip: int = 0, limit: Optional[int] = None, academic_year_id: Optional[int] = None, db: Session = Depends(database.get_db)):
    room = models.Room
    query = db.query(room)
    if academic_year_id is not None:
        query = query.filter(room.id.in_(year_resource_ids("rooms", academic_year_id)))
    return query.order_by(room.id).offset(skip).limit(limit).all()


def _ensure_room_name_unused(db: Session, name: str) -> None:
    name = name.strip()
    for model, detail in (
        (models.CoursePlan, "Кабинет используется в учебном плане"),
        (models.ScheduleEntry, "Кабинет используется в расписании"),
    ):
        if db.query(model.id).filter(or_(func.trim(model.room_name) == name, func.trim(model.room2_name) == name)).first():
            raise HTTPException(status_code=409, detail=detail)
    for model, column in (
        (models.Group, models.Group.curator_room_name),
        (models.CuratorHour, models.CuratorHour.room_name),
        (models.GroupCuratorHourOverride, models.GroupCuratorHourOverride.room_name),
    ):
        if db.query(model.id).filter(func.trim(column) == name).first():
            raise HTTPException(status_code=409, detail="Кабинет используется кураторским или информационным часом")


@router.put("/rooms/{room_id}", response_model=schemas.RoomOut)
def update_room(room_id: int, room_data: schemas.RoomUpdate, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    room = db.get(models.Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Кабинет не найден")
    normalized_name = room_data.name.strip()
    if not normalized_name:
        raise HTTPException(status_code=400, detail="Укажите название кабинета")
    duplicate = db.query(models.Room).filter(models.Room.name == normalized_name, models.Room.id != room_id).first()
    if duplicate:
        raise HTTPException(status_code=409, detail="Кабинет с таким названием уже существует")
    if normalized_name != room.name:
        _ensure_room_name_unused(db, room.name)
    room.name = normalized_name
    room.max_simultaneous_groups = room_data.max_simultaneous_groups
    db.commit()
    db.refresh(room)
    return room


@router.delete("/rooms/{room_id}")
def delete_room(room_id: int, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    room = db.get(models.Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Кабинет не найден")
    ensure_no_catalog_links(db, "rooms", room_id)
    if db.query(models.Teacher.id).filter_by(room_id=room_id).first():
        raise HTTPException(status_code=409, detail="Кабинет назначен преподавателю")
    _ensure_room_name_unused(db, room.name)
    db.delete(room)
    db.commit()
    return {"ok": True}
