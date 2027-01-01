"""Help with the letters of an own flat: contract terms (#2144), utility statement (#2145), defects (#2153).

Everything works on the caller's own contracts and letters only, and needs a full sign-in.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.api.letters import own_document
from app.api.reply_drafts import author, own_contract
from app.auth import require_login
from app.database import get_db
from app.services import contract_reading, purchases, ready_replies, utility_statement
from app.utils import letter_details
from app.utils.features import require_feature
from app.utils.i18n import detect_language, translate

logger = logging.getLogger(__name__)

router = APIRouter(tags=["living"])
DbSession = Annotated[Session, Depends(get_db)]
DATES = [Depends(require_feature("tax_and_deadlines"))]


class ReplyBody(BaseModel):
    """Which letter to start: ``receipts`` asks the landlord for them, ``defect`` tells a shop what is broken."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["receipts", "defect"]


def _refused(request: Request, key: str) -> HTTPException:
    return HTTPException(status_code=409, detail=translate(f"letter_details.{key}", detect_language(request)))


def _asked(request: Request, what: str, number: int, ask: Callable[[], Any]) -> Any:
    try:
        return ask()
    except Exception as exc:  # noqa: BLE001 - whatever the provider raises, nothing has changed
        logger.warning("Could not read %s %s (%s)", what, number, type(exc).__name__)
        raise _refused(request, "failed") from exc


@router.post("/contracts/{contract_id}/read-terms", dependencies=DATES)
@require_login
def read_terms(request: Request, contract_id: int, db: DbSession) -> dict[str, Any]:
    """Let the AI read the terms from the letters of a contract. Nothing is stored.

    Every value comes with the sentence it stands in. ``found`` is empty when no letter names any.
    """
    author(request)
    contract = own_contract(request, db, contract_id)
    if not contract_reading.readable(db, contract):
        raise _refused(request, "off")
    return _asked(request, "contract", contract_id, lambda: contract_reading.read(db, contract)) or {"found": {}}


@router.post("/files/{file_id}/statement/read", dependencies=DATES)
@require_login
def read_statement(request: Request, file_id: int, db: DbSession) -> dict[str, bool]:
    """Let the AI read the items of a utility statement, and those of the year before when they are missing."""
    author(request)
    record = own_document(request, db, file_id)
    if not utility_statement.is_statement(record) or not letter_details.possible(db, record):
        raise _refused(request, "off")
    earlier = utility_statement.before(db, record)
    other = int(earlier.id) if earlier is not None and utility_statement.stored(earlier) is None else None
    found = _asked(request, "statement", file_id, lambda: utility_statement.read(db, record))
    if found and other is not None:
        earlier = own_document(request, db, other)
        if letter_details.possible(db, earlier):
            _asked(request, "statement", other, lambda: utility_statement.read(db, earlier))
    return {"found": found}


@router.post("/files/{file_id}/ready-reply", status_code=201)
@require_login
def start_reply(request: Request, file_id: int, body: ReplyBody, db: DbSession) -> dict[str, int]:
    """Start a letter with a fixed text about a document. It is a draft; nothing is sent."""
    owner_id = author(request)
    record = own_document(request, db, file_id)
    fits = utility_statement.is_statement if body.kind == ready_replies.RECEIPTS else purchases.is_receipt
    if not fits(record):
        raise HTTPException(status_code=422, detail="This letter does not fit the document")
    draft = ready_replies.start(db, owner_id, record, body.kind)
    db.commit()
    return {"id": int(draft.id)}
