"""Manage the calendar subscription link of the signed-in user (#1526)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.utils.calendar_feed import feed_enabled, feed_url, issue_token, revoke_token
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/calendar-feed", tags=["calendar-feed"])
DbSession = Annotated[Session, Depends(get_db)]


def _owner(request: Request) -> str:
    owner = get_current_owner_id(request)
    return owner or "default"


def _base(request: Request) -> str:
    return (settings.public_base_url or str(request.base_url)).rstrip("/")


@router.get("")
@require_login
def get_state(request: Request, db: DbSession) -> dict[str, Any]:
    """Tell whether a link exists.  The URL itself is never shown again after it was created."""
    return {"enabled": feed_enabled(db, _owner(request))}


@router.post("")
@require_login
def create_link(request: Request, db: DbSession) -> dict[str, Any]:
    """Create a link, or replace the old one (which stops working).  The URL is returned once."""
    token = issue_token(db, _owner(request))
    return {"enabled": True, "url": feed_url(_base(request), token)}


@router.delete("")
@require_login
def switch_off(request: Request, db: DbSession) -> dict[str, Any]:
    """Switch the feed off."""
    revoke_token(db, _owner(request))
    return {"enabled": False}
