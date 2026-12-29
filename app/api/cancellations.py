"""Cancellations until their confirmation is there (#2067). Each person only reaches their own, also within a Tribe."""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.letters import own_document
from app.api.reply_drafts import DbSession, author
from app.auth import require_login
from app.models import FileRecord, LetterDraft
from app.services import cancellations as service
from app.utils.attention_items import document_name

router = APIRouter(prefix="/cancellations", tags=["letters"])

#: Nobody waits longer than that for a confirmation.
MAX_WAIT = dt.timedelta(days=366)


class Confirmation(BaseModel):
    """The letter that confirms it, if there is one."""

    model_config = ConfigDict(extra="forbid")

    file_id: int | None = None


class Refusal(BaseModel):
    """A letter that is not the confirmation."""

    model_config = ConfigDict(extra="forbid")

    file_id: int


class Waiting(BaseModel):
    """How long to wait for the confirmation."""

    model_config = ConfigDict(extra="forbid")

    until: dt.date = Field(description="From today to a year ahead")


def _own(request: Request, db: DbSession, draft_id: int) -> tuple[LetterDraft, FileRecord]:
    found = service.find(db, author(request), draft_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return found


def _day(value: dt.date | None) -> str | None:
    return value.isoformat() if value else None


def _as_dict(one: service.Cancellation) -> dict[str, Any]:
    return {
        "id": one.draft.id,
        "file_id": one.record.id,
        "contract_id": one.draft.contract_id,
        "to": one.to,
        "state": one.state,
        "written_on": _day(one.written_on),
        "sent_on": _day(one.sent_on),
        "confirm_by": _day(one.confirm_by),
        "cancel_by": _day(one.cancel_by),
        "tracking": one.tracking,
        "confirmed_on": _day(one.draft.confirmed_at.date()) if one.draft.confirmed_at else None,
        "confirmed_file_id": one.draft.confirmed_file_id,
        "answers": [{"file_id": answer.id, "title": document_name(answer)} for answer in one.answers],
    }


def _done(db: DbSession, found: tuple[LetterDraft, FileRecord]) -> dict[str, Any]:
    db.commit()
    return _as_dict(service.view(db, *found))


@router.get("", summary="Own cancellations with their state")
@require_login
def list_cancellations(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """Return them, first what needs the person. ``state`` is written, sent, delivered, returned, missing or confirmed."""
    return [_as_dict(one) for one in service.overview(db, author(request))]


@router.post("/{draft_id}/confirm", summary="A cancellation is confirmed")
@require_login
def confirm(request: Request, draft_id: int, body: Confirmation, db: DbSession) -> dict[str, Any]:
    """Note the confirmation. Its contract is set to ended and its matter to done."""
    found = _own(request, db, draft_id)
    answer = own_document(request, db, body.file_id) if body.file_id is not None else None
    service.confirm(db, *found, answer)
    return _done(db, found)


@router.delete("/{draft_id}/confirm", summary="Take a confirmation back")
@require_login
def reopen(request: Request, draft_id: int, db: DbSession) -> dict[str, Any]:
    """Follow the cancellation again and open its contract and matter."""
    found = _own(request, db, draft_id)
    service.reopen(db, *found)
    return _done(db, found)


@router.post("/{draft_id}/refuse", summary="A letter is not the confirmation")
@require_login
def refuse(request: Request, draft_id: int, body: Refusal, db: DbSession) -> dict[str, Any]:
    """Do not suggest this letter again."""
    found = _own(request, db, draft_id)
    service.refuse(db, found[0], int(own_document(request, db, body.file_id).id))
    return _done(db, found)


@router.post("/{draft_id}/wait", summary="Wait for the confirmation until a day")
@require_login
def wait(request: Request, draft_id: int, body: Waiting, db: DbSession) -> dict[str, Any]:
    """Set the day of the reminder. It also says that a letter sent without DocuElevate went out."""
    found = _own(request, db, draft_id)
    today = dt.date.today()
    if not today <= body.until <= today + MAX_WAIT:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a day from today to a year ahead")
    service.wait(db, found[0], body.until)
    return _done(db, found)


@router.post("/{draft_id}/ask", status_code=status.HTTP_201_CREATED, summary="Write a letter that asks for it")
@require_login
def ask_again(request: Request, draft_id: int, db: DbSession) -> dict[str, Any]:
    """Start a letter that asks for the confirmation. It is a draft; nothing is sent."""
    letter = service.ask_again(db, _own(request, db, draft_id)[0])
    db.commit()
    return {"draft_id": letter.id}
