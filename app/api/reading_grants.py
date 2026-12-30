"""Who may read all my letters, and whose letters I may read. Everybody decides only about their own letters."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.utils import reading_grants
from app.utils.audit_service import record_event_from_request
from app.utils.token_scopes import is_limited_token
from app.utils.tribe_people import tribe_people
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/reading-grants", tags=["sharing"])
DbSession = Annotated[Session, Depends(get_db)]


def overview(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """Return everyone in the Tribes of *owner_id*: may they read my letters, and may I read theirs."""
    readers, givers = reading_grants.readers_of(db, owner_id), reading_grants.givers_for(db, owner_id)
    return [
        {
            "user_id": one.user_id,
            "name": one.name,
            "color": one.color,
            "may_read_mine": one.user_id in readers,
            "lets_me_read": one.user_id in givers,
        }
        for one in tribe_people(db, owner_id)
        if one.user_id and not one.is_self
    ]


def _me(request: Request) -> str:
    """Return the signed-in user, or raise: a token with limited scopes must not widen who reads something."""
    if is_limited_token(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This needs a full sign-in")
    owner_id = get_current_owner_id(request)
    if not owner_id or not settings.multi_user_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return owner_id


def _audit(db: Session, request: Request, action: str, user_id: str) -> None:
    record_event_from_request(db, request, action=action, resource_type="user", resource_id=user_id)


@router.get("", summary="Who may read all my letters, and whose I may read")
@require_login
def list_grants(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """List the members of the caller's Tribes with both directions."""
    return overview(db, _me(request))


@router.put("/{user_id}", summary="Let a member of your Tribe read all your letters")
@require_login
def allow(request: Request, user_id: str, db: DbSession) -> dict[str, Any]:
    """Open the caller's letters, also future ones, for reading. Repeating it changes nothing."""
    me = _me(request)
    if user_id not in {one["user_id"] for one in overview(db, me)}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This person is not in your Tribe")
    if reading_grants.allow(db, me, user_id):
        _audit(db, request, "reading_allowed", user_id)
    return {"user_id": user_id, "may_read_mine": True}


@router.delete("/{user_id}", summary="Take the permission to read all your letters back")
@require_login
def end(request: Request, user_id: str, db: DbSession) -> dict[str, Any]:
    """End it at once. It also works for somebody who has left the Tribe. Letters passed on one by one stay."""
    me = _me(request)
    if reading_grants.end(db, me, user_id):
        _audit(db, request, "reading_ended", user_id)
    return {"user_id": user_id, "may_read_mine": False}
