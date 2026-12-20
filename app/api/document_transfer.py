"""Hand your own documents to another member of a shared Tribe."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, PositiveInt
from sqlalchemy.orm import Session

from app.api.tribes import _current_user_id
from app.config import settings
from app.database import get_db
from app.models import FileRecord, Tribe
from app.utils.document_transfer import Visibility, after_commit, can_transfer_to, transfer, transfer_targets
from app.utils.user_scope import get_file_role

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/files/owner-transfer", tags=["Document transfer"])
DbSession = Annotated[Session, Depends(get_db)]


class TransferBody(BaseModel):
    """Documents to hand over, the member who gets them and the Tribe they move into."""

    file_ids: list[PositiveInt] = Field(min_length=1, max_length=500)
    user_id: str = Field(min_length=1, max_length=255)
    tribe_id: str = Field(min_length=1, max_length=64)
    visibility: Visibility = "private"
    deliver: bool = True


def _require_multi_user() -> None:
    if not settings.multi_user_enabled:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Multi-user mode is not enabled")


@router.get("/targets")
def list_targets(request: Request, db: DbSession) -> dict[str, Any]:
    """Members of your Tribes you can hand documents to (empty when you share no Tribe)."""
    _require_multi_user()
    return {"targets": transfer_targets(db, _current_user_id(request))}


@router.post("")
def transfer_documents(request: Request, body: TransferBody, db: DbSession) -> dict[str, Any]:
    """Make another member of a shared Tribe the owner of your documents.

    Only the owner of every selected document may hand it over. The documents
    move into the chosen Tribe; with ``visibility="private"`` only the new
    owner can read them afterwards.
    """
    _require_multi_user()
    actor = _current_user_id(request)
    if not can_transfer_to(db, actor, body.tribe_id, body.user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose another member of one of your Tribes")
    tribe = db.get(Tribe, body.tribe_id)
    if tribe is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose another member of one of your Tribes")

    requested = set(body.file_ids)
    records = db.query(FileRecord).filter(FileRecord.id.in_(requested)).all()
    # All or nothing, and the same answer for "missing" and "not yours", so other
    # people's document ids stay opaque.
    if len(records) != len(requested) or any(get_file_role(r, actor, db) != "owner" for r in records):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "One or more of your documents were not found")
    if any(r.legal_hold for r in records):
        raise HTTPException(status.HTTP_409_CONFLICT, "A document under legal hold cannot change its owner")

    result = transfer(db, records, actor_id=actor, tribe=tribe, target_id=body.user_id, visibility=body.visibility)
    try:
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Document transfer failed")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Could not hand over the documents")
    queued = after_commit(db, result, target_id=body.user_id, deliver=body.deliver)
    logger.info(
        "Transferred %d document(s) into tribe=%s visibility=%s deliveries=%d",
        len(result.moved_ids),
        body.tribe_id,
        body.visibility,
        queued,
    )
    return {
        "moved_count": len(result.moved_ids),
        "moved_ids": result.moved_ids,
        "owner_id": body.user_id,
        "tribe_id": body.tribe_id,
        "visibility": body.visibility,
        "deliveries_queued": queued,
    }
