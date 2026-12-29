"""Own texts for letters (#2064): list, keep, use, remove. Each person only reaches their own, also within a Tribe."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from app.api.reply_drafts import DbSession, author, draft_to_dict, own_draft, refused
from app.auth import require_login
from app.models import LetterText
from app.services import letter_texts as service
from app.services.reply_drafts import ReplyError

router = APIRouter(prefix="/letters/texts", tags=["letters"])


class KeepText(BaseModel):
    """Which letter to keep, and how the person calls it."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    draft_id: int
    name: Annotated[str, StringConstraints(min_length=1, max_length=80)]

    @field_validator("name")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Only one line of text")
        return value


class UseText(BaseModel):
    """Which letter takes the text."""

    model_config = ConfigDict(extra="forbid")

    draft_id: int


def _own(request: Request, db: DbSession, text_id: int) -> LetterText:
    row = service.find(db, author(request), text_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return row


def _as_dict(row: LetterText) -> dict[str, Any]:
    return {"id": row.id, "name": row.name, "subject": row.subject, "body": row.body, "closing": row.closing}


@router.get("", summary="Own texts for letters")
@require_login
def get_texts(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """Return the caller's texts by name."""
    return [_as_dict(row) for row in service.texts_of(db, author(request))]


@router.post("", status_code=status.HTTP_201_CREATED, summary="Keep the text of a letter")
@require_login
def keep_text(request: Request, body: KeepText, db: DbSession) -> dict[str, Any]:
    """Keep subject, text and closing of one of your letters. The addresses do not go along."""
    draft = own_draft(request, db, body.draft_id)
    try:
        row = service.keep(db, draft, body.name)
    except ReplyError as exc:
        raise refused(request, exc) from exc
    db.commit()
    return _as_dict(row)


@router.post("/{text_id}/use", summary="Put an own text into a letter")
@require_login
def use_text(request: Request, text_id: int, body: UseText, db: DbSession) -> dict[str, Any]:
    """Replace subject, text and closing of a draft. ``undo`` on the draft brings the ones before back."""
    row, draft = _own(request, db, text_id), own_draft(request, db, body.draft_id)
    try:
        service.use(db, draft, row)
    except ReplyError as exc:
        raise refused(request, exc) from exc
    db.commit()
    return draft_to_dict(db, draft)


@router.delete("/{text_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Remove an own text")
@require_login
def delete_text(request: Request, text_id: int, db: DbSession) -> None:
    """Remove it. Letters that were written with it stay as they are."""
    db.delete(_own(request, db, text_id))
    db.commit()
