"""Matters (#1936): which letters belong together, and what a person decides about it.

Reading follows :func:`app.services.matters.visible_matters`: others see a matter only when they may see every letter
in it. Changing one is up to its owner; everybody else gets ``404``.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session, defer

from app.auth import require_login
from app.database import get_db
from app.models import FileRecord, Matter, MatterDocument
from app.services import matters as service
from app.utils.attention_items import document_name
from app.utils.user_scope import apply_owner_filter

router = APIRouter(tags=["matters"])

DbSession = Annotated[Session, Depends(get_db)]


class MatterBody(BaseModel):
    """What the owner may change. Unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=service.MAX_TITLE)
    state: Literal["open", "waiting", "done"] | None = None
    waiting_until: dt.date | None = None

    @model_validator(mode="after")
    def _date_belongs_to_waiting(self) -> MatterBody:
        if (self.state == service.WAITING) != (self.waiting_until is not None):
            raise ValueError("waiting needs a date, and only waiting has one")
        return self


class PlaceBody(BaseModel):
    """Where a letter belongs: in a matter, together with another letter, or (both empty) in no matter."""

    model_config = ConfigDict(extra="forbid")

    matter_id: int | None = None
    with_file_id: int | None = None

    @model_validator(mode="after")
    def _only_one(self) -> PlaceBody:
        if self.matter_id is not None and self.with_file_id is not None:
            raise ValueError("Give matter_id or with_file_id, not both")
        return self


def _to_dict(db: Session, request: Request, matter: Matter) -> dict[str, Any]:
    """Return a matter with those of its letters that the caller may see."""
    query = (
        db.query(MatterDocument, FileRecord)
        .join(FileRecord, FileRecord.id == MatterDocument.file_id)
        .options(defer(FileRecord.ocr_text))
        .filter(MatterDocument.matter_id == matter.id, MatterDocument.status == service.LINKED)
    )
    letters = []
    for link, record in apply_owner_filter(query, request):
        day = service.letter_day(record)
        letters.append(
            {
                "file_id": record.id,
                "title": document_name(record),
                "date": day.isoformat() if day else None,
                "direction": link.direction,
                "source": link.source,
            }
        )
    return {
        "id": matter.id,
        "title": matter.title,
        "counterparty": matter.counterparty,
        "state": matter.state,
        "state_source": matter.state_source,
        "state_at": matter.state_at.isoformat() if matter.state_at else None,
        "done_reason": matter.done_reason,
        "waiting_until": matter.waiting_until.isoformat() if matter.waiting_until else None,
        "is_owner": service.is_own(request, matter.owner_id),
        "letters": sorted(letters, key=lambda letter: (letter["date"] or "", letter["file_id"])),
    }


def _own_matter(db: Session, request: Request, matter_id: int) -> Matter:
    matter = service.visible_matters(db, request).filter(Matter.id == matter_id).first()
    if matter is None or not service.is_own(request, matter.owner_id):
        raise HTTPException(status_code=404, detail="Matter not found")
    return matter


def _visible_letter(db: Session, request: Request, file_id: int) -> FileRecord:
    record = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id == file_id).first()
    if record is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return record


def _own_letter(db: Session, request: Request, file_id: int) -> FileRecord:
    record = _visible_letter(db, request, file_id)
    if not service.is_own(request, record.owner_id):
        raise HTTPException(status_code=404, detail="Document not found")
    return record


def _place(db: Session, request: Request, record: FileRecord) -> dict[str, Any]:
    """Return the matter of a letter, or a hint at one that may fit. Only the owner gets the hint."""
    own = service.is_own(request, record.owner_id)
    current = service.linked_matter(db, int(record.id))
    hint = None
    if current is not None:
        current = service.visible_matters(db, request).filter(Matter.id == current.id).first()
    elif own:
        near = service.hint_for(db, record)
        hint = service.visible_matters(db, request).filter(Matter.id == near.id).first() if near else None
    return {
        "matter": _to_dict(db, request, current) if current else None,
        "hint": {"id": hint.id, "title": hint.title} if hint else None,
    }


@router.get("/matters")
@require_login
def list_matters(
    request: Request, db: DbSession, state: Literal["open", "waiting", "done", "all"] = "open"
) -> dict[str, Any]:
    """List the matters the caller may see, the one changed last first."""
    query = service.visible_matters(db, request)
    if state != "all":
        query = query.filter(Matter.state == state)
    rows = query.order_by(Matter.updated_at.desc(), Matter.id.desc()).all()
    return {"matters": [_to_dict(db, request, matter) for matter in rows]}


@router.get("/matters/{matter_id}")
@require_login
def get_matter(request: Request, matter_id: int, db: DbSession) -> dict[str, Any]:
    """Return one matter with its letters, the oldest first."""
    matter = service.visible_matters(db, request).filter(Matter.id == matter_id).first()
    if matter is None:
        raise HTTPException(status_code=404, detail="Matter not found")
    return _to_dict(db, request, matter)


@router.patch("/matters/{matter_id}")
@require_login
def update_matter(request: Request, matter_id: int, body: MatterBody, db: DbSession) -> dict[str, Any]:
    """Rename a matter, wait for a reply until a day, set it to done, or open it again."""
    matter = _own_matter(db, request, matter_id)
    if body.title is not None:
        matter.title = body.title.strip() or matter.title
        matter.title_source = service.BY_USER
    if body.state is not None:
        service.set_state(matter, body.state, source=service.BY_USER, reason=service.BY_USER)
        matter.waiting_until = body.waiting_until
    db.commit()
    return _to_dict(db, request, matter)


@router.get("/files/{file_id}/matter")
@require_login
def matter_of_letter(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Return the ``matter`` of a letter, or a ``hint`` at one of the same sender without a shared number."""
    return _place(db, request, _visible_letter(db, request, file_id))


@router.put("/files/{file_id}/matter")
@require_login
def place_letter(request: Request, file_id: int, body: PlaceBody, db: DbSession) -> dict[str, Any]:
    """Put a letter into a matter or together with another letter, or take it out. No rule changes this again."""
    record = _own_letter(db, request, file_id)
    service.lock_owner(db, record.owner_id)
    if body.matter_id is not None:
        matter = _own_matter(db, request, body.matter_id)
        if matter.owner_id != record.owner_id:
            raise HTTPException(status_code=404, detail="Matter not found")
        service.move(db, record, matter)
    elif body.with_file_id is not None:
        other = _own_letter(db, request, body.with_file_id)
        if other.id == record.id or other.owner_id != record.owner_id:
            raise HTTPException(status_code=422, detail="Choose another letter of the same person")
        service.bring_together(db, record, other)
    else:
        service.take_out(db, record)
    db.commit()
    return _place(db, request, record)
