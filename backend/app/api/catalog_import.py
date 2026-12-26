"""Preview and apply imports to the active academic year."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import database, models
from ..security import require_admin
from ..services.catalog_import import CatalogImport, FileKind, FORMATS, MAX_FILE_BYTES
from ..services.year_catalog import require_active_catalog_year

router = APIRouter(prefix="/catalog-import", dependencies=[Depends(require_admin)])


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    year_id: PositiveInt
    files: dict[FileKind, str] = Field(min_length=1, max_length=len(FORMATS))
    revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


async def batch_body(request: Request) -> Batch:
    body = bytearray()
    max_bytes = MAX_FILE_BYTES * len(FORMATS) + 100_000
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise HTTPException(413, "Слишком большой пакет CSV.")
        body.extend(chunk)
    try:
        return Batch.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Проверьте выбранный учебный год и набор файлов CSV.") from None


def prepare(db: Session, batch: Batch):
    require_active_catalog_year(db, batch.year_id)
    return CatalogImport(db, db.get(models.AcademicYear, batch.year_id), batch.files)


@router.get("/templates/{kind}")
def download_template(kind: FileKind):
    columns = ";".join(FORMATS[kind].model_fields)
    return Response("\ufeff" + columns + "\r\n", media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{kind}.csv"',
        "Cache-Control": "no-store",
    })


@router.post("/preview")
def preview(response: Response, batch: Batch = Depends(batch_body), db: Session = Depends(database.get_db)):
    response.headers["Cache-Control"] = "no-store"
    return prepare(db, batch).inspect()


@router.post("/apply")
def apply(response: Response, batch: Batch = Depends(batch_body), db: Session = Depends(database.get_db)):
    if batch.revision is None:
        raise HTTPException(422, "Сначала проверьте файлы.")
    db.connection().execute(text("BEGIN IMMEDIATE"))
    importer = prepare(db, batch)
    report = importer.inspect()
    if batch.revision != report["revision"] or report["summary"]["error"]:
        raise HTTPException(409, "Данные изменились или содержат ошибки. Проверьте файлы ещё раз.")
    try:
        importer.save()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Записи не удалось сохранить. Обновите проверку и проверьте конфликты.") from None
    response.headers["Cache-Control"] = "no-store"
    return report["summary"]
