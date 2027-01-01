"""Note that a letter was posted without DocuElevate, with its receipt (#1945). Only the owner of the letter does."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.letters import own_document
from app.api.reply_drafts import author
from app.auth import require_login
from app.database import get_db
from app.models import LetterProof
from app.services import letter_proofs as service

router = APIRouter(tags=["letters"])
DbSession = Annotated[Session, Depends(get_db)]


class ProofBody(BaseModel):
    """When and how the letter was posted, and the document that shows it."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", hide_input_in_errors=True)

    sent_on: dt.date
    way: Literal["letter", "drop", "hand", "fax", "person"] = Field(
        default="letter", description="drop: registered into the letter box, hand: against signature, person: handed in"
    )
    tracking_code: str = Field(default="", pattern=r"^[A-Za-z0-9 ]{0,40}$")
    receipt_id: int | None = Field(default=None, description="The scanned receipt, a document of the same owner")


@router.post("/files/{file_id}/proofs", status_code=status.HTTP_201_CREATED, summary="Note that a letter was posted")
@require_login
def add_proof(request: Request, file_id: int, body: ProofBody, db: DbSession) -> dict[str, Any]:
    """Note the day, the way and the receipt. The letter shows up as sent in its matter, never as delivered."""
    owner = author(request)
    record = own_document(request, db, file_id)
    if body.sent_on > dt.date.today():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The day is in the future")
    if body.receipt_id == file_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A letter is no receipt for itself")
    receipt = own_document(request, db, body.receipt_id) if body.receipt_id is not None else None
    try:
        row = service.add(
            db,
            owner,
            record,
            way=body.way,
            sent_on=body.sent_on,
            tracking_code=body.tracking_code,
            receipt=receipt,
        )
    except service.TooManyProofs as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, f"At most {service.MOST} notes per letter") from exc
    db.commit()
    return next(one for one in service.proofs_of(db, owner, [file_id])[file_id] if one["id"] == row.id)


@router.delete("/letter-proofs/{proof_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete such a note")
@require_login
def delete_proof(request: Request, proof_id: int, db: DbSession) -> None:
    """Delete the note. The receipt stays where it is."""
    row = db.query(LetterProof).filter_by(id=proof_id, owner_id=author(request)).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Note not found")
    service.remove(db, row)
    db.commit()
