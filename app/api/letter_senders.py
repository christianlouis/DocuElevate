"""Senders of own letters (#2058): list, add, change, remove. Each person only reaches their own, also within a Tribe."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import Field, StringConstraints, field_validator

from app.api.reply_drafts import DbSession, Line, LookBody, OwnAddress, author
from app.auth import require_login
from app.services import letter_fonts
from app.services import letter_senders as service
from app.utils.i18n import detect_language, translate

router = APIRouter(prefix="/letters/senders", tags=["letters"])


class SenderBody(OwnAddress):
    """One sender. Only the fields that are sent change."""

    label: str = Field(default="", max_length=40, description="Only for the list; it never appears in a letter")
    phone: str = Field(default="", max_length=40)
    email: Annotated[str, StringConstraints(max_length=80, pattern=r"^([^@\s]+@[^@\s]+)?$")] = ""
    closing: Line = Field(default="", description="The words above the signature, when they differ from the usual ones")
    under_name: Line = Field(default="", description="A line below the typed name")
    signature: Literal["none", "picture", "space"] = "none"
    look: LookBody | None = Field(default=None, description="Null: like the letter before")
    is_default: bool = False

    @field_validator("label", "phone", "closing", "under_name")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Only one line of text")
        return value


class NewSender(SenderBody):
    """A new sender has at least a name."""

    name: Annotated[str, StringConstraints(min_length=1, max_length=80)]


def _list(db: DbSession, owner_id: str) -> list[dict[str, Any]]:
    return [service.as_dict(row) for row in service.senders_of(db, owner_id)]


def _values(request: Request, db: DbSession, owner_id: str, body: SenderBody) -> dict[str, Any]:
    values = body.model_dump(exclude_unset=True)
    font = str((values.get("look") or {}).get("font") or "")
    if font.startswith(letter_fonts.PREFIX) and letter_fonts.find(db, owner_id, font) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, translate("reply.error_no_font", detect_language(request)))
    return values


@router.get("", summary="Own senders")
@require_login
def get_senders(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """Return the caller's senders, the default first."""
    return _list(db, author(request))


@router.post("", status_code=status.HTTP_201_CREATED, summary="Add a sender")
@require_login
def post_sender(request: Request, body: NewSender, db: DbSession) -> list[dict[str, Any]]:
    """Keep a sender. The first one is the default. Returns all senders."""
    owner_id = author(request)
    if service.save(db, owner_id, _values(request, db, owner_id, body)) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, translate("sender.error_too_many", detect_language(request)))
    db.commit()
    return _list(db, owner_id)


@router.patch("/{sender_id}", summary="Change a sender")
@require_login
def patch_sender(request: Request, sender_id: int, body: SenderBody, db: DbSession) -> list[dict[str, Any]]:
    """Change it for further letters. Letters that exist already keep what they have. Returns all senders."""
    owner_id = author(request)
    row = service.find(db, owner_id, sender_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    service.save(db, owner_id, _values(request, db, owner_id, body), row)
    db.commit()
    return _list(db, owner_id)


@router.delete("/{sender_id}", summary="Remove a sender")
@require_login
def delete_sender(request: Request, sender_id: int, db: DbSession) -> list[dict[str, Any]]:
    """Remove it. Its letters stay as they are. Returns the senders that are left."""
    owner_id = author(request)
    row = service.find(db, owner_id, sender_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    service.remove(db, row)
    db.commit()
    return _list(db, owner_id)
