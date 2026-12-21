"""Own topic folders of the signed-in user (#1609); the Tribe default lives in ``app.api.tribes``."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import UserProfile
from app.utils.default_tree import STRUCTURES, clean_structure, user_structure
from app.utils.topic_folders import (
    FALLBACK_TOPIC,
    MAX_TOPIC_LENGTH,
    MAX_TOPICS,
    TopicListError,
    clean_topics,
    dump,
    user_topics,
)
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/account/topic-folders", tags=["topic-folders"])
DbSession = Annotated[Session, Depends(get_db)]


class TopicList(BaseModel):
    """An ordered list of topic names; an empty list removes it.

    ``filing_structure`` (#1617) is ``simple`` or ``recommended``; left out, the stored choice stays; ``""`` removes
    it, so the Tribe default applies again.
    """

    topics: list[str] = Field(default_factory=list, max_length=MAX_TOPICS * 2)
    filing_structure: str | None = Field(default=None, max_length=20)


def _owner(request: Request) -> str:
    return get_current_owner_id(request) or "default"


def _payload(db: Session, owner: str) -> dict[str, Any]:
    return {
        "topics": user_topics(db, owner),
        "filing_structure": user_structure(db, owner),
        "filing_structures": list(STRUCTURES),
        "fallback": FALLBACK_TOPIC,
        "max_topics": MAX_TOPICS,
        "max_length": MAX_TOPIC_LENGTH,
    }


@router.get("")
@require_login
def get_topics(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the user's own list (empty when none is set)."""
    return _payload(db, _owner(request))


@router.put("")
@require_login
def set_topics(request: Request, body: TopicList, db: DbSession) -> dict[str, Any]:
    """Replace the user's list. Only future documents use it; filed documents do not move."""
    owner = _owner(request)
    try:
        topics = clean_topics(body.topics)
        structure = clean_structure(body.filing_structure)
    except (TopicListError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    profile = db.query(UserProfile).filter(UserProfile.user_id == owner).first()
    if profile is None:
        profile = UserProfile(user_id=owner)
        db.add(profile)
    profile.topic_folders = dump(topics)
    if body.filing_structure is not None:
        profile.filing_structure = structure
    db.commit()
    return _payload(db, owner)
