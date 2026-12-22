"""REST API of the guided setup (#1607); the MCP tools (#1611) use the same service."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.services import setup_interview
from app.services.setup_interview import InterviewAnswers
from app.utils.i18n import detect_language, translate
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/onboarding/interview", tags=["onboarding"])
DbSession = Annotated[Session, Depends(get_db)]


class ConfirmedFolder(BaseModel):
    """A destination and its new folder, exactly as shown to the person."""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(ge=1)
    folder: str = Field(min_length=1, max_length=500)


class FilingBody(BaseModel):
    """The folders the person confirmed; destinations left out keep theirs."""

    model_config = ConfigDict(extra="forbid")

    destinations: list[ConfirmedFolder] = Field(default_factory=list, max_length=100)


def _owner(request: Request) -> str:
    owner = get_current_owner_id(request)
    if not owner:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return owner


@router.get("", summary="Questions, answers and next steps of the guided setup")
@require_login
def get_interview(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the questions in the caller's language, the stored answers and what follows from them."""
    return setup_interview.overview(db, request, _owner(request), detect_language(request))


@router.put("", summary="Store the answers of the guided setup")
@require_login
def put_answers(request: Request, body: InterviewAnswers, db: DbSession) -> dict[str, Any]:
    """Store the answers and return the next steps. No folder and no other setting changes."""
    owner = _owner(request)
    setup_interview.save_answers(db, owner, body)
    return setup_interview.overview(db, request, owner, detect_language(request))


@router.post("/filing", summary="File new documents the way the answers say")
@require_login
def confirm_filing(request: Request, body: FilingBody, db: DbSession) -> dict[str, Any]:
    """Set the filing structure and the confirmed folders. Documents that are filed already do not move."""
    owner = _owner(request)
    locale = detect_language(request)
    try:
        setup_interview.apply_filing(db, owner, {item.id: item.folder for item in body.destinations})
    except setup_interview.FilingOutdated:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=translate("guided_setup.outdated", locale)) from None
    return setup_interview.overview(db, request, owner, locale)
