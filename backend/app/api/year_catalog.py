"""Manage the resources attached to an academic year."""

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, PositiveInt
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .. import database, models
from ..security import require_admin
from ..services.year_catalog import RESOURCE_MODELS, ResourceKind, referenced_resources, require_active_catalog_year

router = APIRouter(prefix="/academic-years/{year_id}/catalog")


class CatalogSelection(BaseModel):
    ids: list[PositiveInt] = Field(min_length=1, max_length=500)


@router.post("/{kind}", status_code=204)
def add_year_resources(year_id: int, kind: ResourceKind, selection: CatalogSelection,
                       active_only: bool = False, _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    if db.get(models.AcademicYear, year_id) is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден.")
    if active_only:
        require_active_catalog_year(db, year_id)
    model = RESOURCE_MODELS[kind]
    ids = sorted(set(selection.ids))
    existing = db.scalars(select(model.id).where(model.id.in_(ids))).all()
    if len(existing) != len(ids):
        raise HTTPException(status_code=404, detail="Одна из записей больше не существует в базе колледжа.")
    table = models.YEAR_CATALOG_TABLES[kind]
    statement = insert(table).on_conflict_do_nothing(index_elements=[table.c.academic_year_id, table.c.resource_id])
    db.execute(statement, [{"academic_year_id": year_id, "resource_id": item} for item in ids])
    db.commit()
    return Response(status_code=204)


@router.delete("/{kind}/{resource_id}", status_code=204)
def remove_year_resource(year_id: int, kind: ResourceKind, resource_id: int, active_only: bool = False,
                         _: models.User = Depends(require_admin), db: Session = Depends(database.get_db)):
    db.connection().execute(text("BEGIN IMMEDIATE"))
    if db.get(models.AcademicYear, year_id) is None:
        raise HTTPException(status_code=404, detail="Учебный год не найден.")
    if active_only:
        require_active_catalog_year(db, year_id)
    model = RESOURCE_MODELS[kind]
    if db.execute(select(model.id).where(model.id == resource_id,
                                       model.id.in_(referenced_resources(kind, year_id)))).first():
        raise HTTPException(
            status_code=409,
            detail="Запись уже используется в этом году. Сначала уберите связанные назначения, семестры или записи расписания.",
        )
    table = models.YEAR_CATALOG_TABLES[kind]
    db.execute(delete(table).where(table.c.academic_year_id == year_id, table.c.resource_id == resource_id))
    db.commit()
    return Response(status_code=204)
