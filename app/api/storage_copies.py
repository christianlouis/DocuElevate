"""Copy existing documents to a newly connected storage: the question, the progress and the buttons."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.integrations import CurrentOwner
from app.database import get_db
from app.services import storage_copies
from app.utils.i18n import detect_language, translate

router = APIRouter(prefix="/storage-copies", tags=["integrations"])

DbSession = Annotated[Session, Depends(get_db)]


class StorageCopyAction(BaseModel):
    """What the person chose."""

    action: Literal["offer", "start", "pause", "resume", "close"]
    #: Only with ``start``: whether documents from the Tribe go there, now and in future.
    tribe: bool | None = None


@router.get("", summary="Questions and runs that copy existing documents to a storage")
def list_storage_copies(request: Request, db: DbSession, owner_id: CurrentOwner) -> list[dict[str, Any]]:
    """Return one card per destination of the caller that has a question or a run."""
    return storage_copies.cards(db, owner_id, detect_language(request))


@router.post("/{integration_id}", summary="Answer the question, or pause and resume the run")
def act_on_storage_copy(
    integration_id: int, body: StorageCopyAction, request: Request, db: DbSession, owner_id: CurrentOwner
) -> dict[str, Any]:
    """Carry out one action on the caller's own destination and return all cards.

    ``message`` says so when somebody asks for the question but nothing is left to copy.
    """
    locale = detect_language(request)
    try:
        row = storage_copies.act(db, owner_id, integration_id, body.action, body.tribe)
    except storage_copies.StorageCopyError as exc:
        raise HTTPException(status_code=409, detail=translate("storage_copy.conflict", locale)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="Destination not found")
    shown = storage_copies.cards(db, owner_id, locale)
    nothing = body.action == "offer" and all(one["integration_id"] != integration_id for one in shown)
    return {"cards": shown, "message": translate("storage_copy.nothing", locale) if nothing else None}
