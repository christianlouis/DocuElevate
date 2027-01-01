"""Everything that is missing (#1948) and where to fetch it (#1951). Everybody sees and answers only their own."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FileRecord
from app.services import missing_documents as service
from app.utils.i18n import detect_language
from app.utils.start_page import own_files
from app.utils.token_scopes import ALL, PAYMENTS_READ, request_token_scopes
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/missing", tags=["missing documents"])
DbSession = Annotated[Session, Depends(get_db)]
Key = Annotated[str, Field(min_length=3, max_length=200)]


class AnswerBody(BaseModel):
    """What the person says about some entries."""

    model_config = ConfigDict(extra="forbid")
    keys: list[Key] = Field(min_length=1, max_length=100)
    answer: Literal["not_needed", "there", "open"]


class PortalBody(BaseModel):
    """Where the letters of the sender of an entry are downloaded; empty forgets it."""

    model_config = ConfigDict(extra="forbid")
    key: Key
    url: str | None = Field(default=None, max_length=500)


class FileBody(BaseModel):
    """The file that was fetched for an entry."""

    model_config = ConfigDict(extra="forbid")
    key: Key
    upload_hash: str = Field(pattern=r"^[0-9a-f]{64}$", description="SHA-256 of the file that is uploaded")


def _may_read_payments(request: Request) -> bool:
    scopes = request_token_scopes(request)
    return scopes is None or ALL in scopes or PAYMENTS_READ in scopes


def entries_of(db: Session, request: Request) -> list[service.Entry]:
    """Return what is missing for the caller and keep the number for the start page."""
    owner_id = get_current_owner_id(request)
    with_payments = _may_read_payments(request)
    entries = service.collect(
        db,
        owner_id,
        own_files(db.query(FileRecord), request, owner_id),
        detect_language(request),
        request=request,
        with_payments=with_payments,
    )
    if with_payments:
        service.remember_count(owner_id, entries)
    return entries


@router.get("")
@require_login
def list_missing(request: Request, db: DbSession) -> dict[str, Any]:
    """Return what is missing: what it is, since when, and where to get it."""
    return {"entries": [one.as_dict() for one in entries_of(db, request)]}


@router.post("/answer")
@require_login
def answer_entries(request: Request, body: AnswerBody, db: DbSession) -> dict[str, int]:
    """Store that documents are not needed or already there, for their period only, or take that back."""
    owner_id = get_current_owner_id(request)
    try:
        for key in body.keys:
            service.answer(db, owner_id, key, body.answer)
    except LookupError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail="Entry not found") from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="This answer does not fit the entry") from exc
    db.commit()
    return {"answered": len(body.keys)}


@router.put("/portal")
@require_login
def put_portal(request: Request, body: PortalBody, db: DbSession) -> dict[str, str]:
    """Store the address where the person downloads the letters of this sender."""
    entry = next((one for one in entries_of(db, request) if one.key == body.key), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="Entry not found")
    try:
        url = service.set_portal(db, get_current_owner_id(request), entry, body.url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="The address must start with https://") from exc
    db.commit()
    return {"url": url}


@router.put("/file")
@require_login
def put_file(request: Request, body: FileBody, db: DbSession) -> dict[str, str]:
    """Say which uploaded file belongs to an entry. It is ticked off as soon as the file is processed."""
    try:
        there = service.announce_file(db, get_current_owner_id(request), body.key, body.upload_hash)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Entry not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="No file can be handed over for this entry") from exc
    db.commit()
    return {"state": service.THERE if there else service.UPLOADED}
