from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..licensing import LicenseError, LicenseStorageError, MAX_TOKEN_LENGTH
from ..security import require_owner

router = APIRouter(dependencies=[Depends(require_owner)])


class Activation(BaseModel):
    token: str = Field(min_length=1, max_length=MAX_TOKEN_LENGTH)


@router.get("/license/")
def license_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    store = request.app.state.license_store
    try:
        return store.status() if store else {"status": "disabled"}
    except LicenseStorageError as exc:
        raise HTTPException(503, str(exc), headers={"Cache-Control": "no-store"}) from exc


@router.post("/license/")
def activate_license(data: Activation, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    store = request.app.state.license_store
    if not store:
        raise HTTPException(404, "Лицензирование в этой сборке выключено.")
    try:
        return store.activate(data.token.strip())
    except LicenseError as exc:
        raise HTTPException(400, str(exc), headers={"Cache-Control": "no-store"}) from exc
    except LicenseStorageError as exc:
        raise HTTPException(503, str(exc), headers={"Cache-Control": "no-store"}) from exc
