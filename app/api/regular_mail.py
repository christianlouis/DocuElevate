"""Hints about regular mail that did not arrive (#1947). Everybody sees and answers only their own."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import RegularMailHint
from app.services import regular_mail as service
from app.utils.fact_reminders import instance_now
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/regular-mail", tags=["regular-mail"])

DbSession = Annotated[Session, Depends(get_db)]


class AnswerBody(BaseModel):
    """What the owner says about a missing letter."""

    model_config = ConfigDict(extra="forbid")

    answer: Literal["later", "skip", "end", "undo", "watch"]


@router.get("")
@require_login
def list_hints(request: Request, db: DbSession) -> dict[str, list[dict[str, Any]]]:
    """Return the caller's open questions about missing letters and the series that were ended."""
    found = service.page_hints(db, get_current_owner_id(request))
    return {state: [service.hint_to_dict(hint) for hint in hints] for state, hints in found.items()}


@router.post("/{hint_id}/answer")
@require_login
def answer_hint(request: Request, hint_id: int, body: AnswerBody, db: DbSession) -> dict[str, Any]:
    """Store the answer to one question, or take it back."""
    hint = service.hints_of(db, get_current_owner_id(request)).filter(RegularMailHint.id == hint_id).first()
    if hint is None:
        raise HTTPException(status_code=404, detail="Hint not found")
    try:
        service.answer(hint, body.answer, instance_now().date())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="This answer does not fit any more") from exc
    db.commit()
    return service.hint_to_dict(hint)
