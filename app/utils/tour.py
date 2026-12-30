"""The short tour of the new interface for people who were invited into a Tribe.

It opens by itself on the start page and the letter list until the person closed it once. Anybody can open it again
from the account menu. Whether it was seen is kept in the person's own profile, next to the state of the first setup.
"""

import json
import logging
from typing import Any

from sqlalchemy.orm import Session
from starlette.requests import Request

from app.database import SessionLocal
from app.models import UserProfile
from app.services.tribe_invitations import tribe_joined_as_guest

logger = logging.getLogger(__name__)

#: Key inside ``UserProfile.onboarding_journey_state``.
TOUR_KEY = "tour_seen"
#: Session entry: this session knows that the tour does not open by itself.
SESSION_KEY = "ui_tour_done"


def _journey(profile: UserProfile | None) -> dict[str, Any]:
    try:
        journey = json.loads(str(profile.onboarding_journey_state or "{}")) if profile else {}
    except (TypeError, ValueError):
        return {}
    return journey if isinstance(journey, dict) else {}


def is_waiting(db: Session, owner_id: str | None) -> bool:
    """Return whether the tour should open by itself: for invited people who have not closed it yet."""
    if not owner_id:
        return False
    profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
    return _journey(profile).get(TOUR_KEY) is not True and tribe_joined_as_guest(db, owner_id) is not None


def waiting_for(request: Request) -> bool:
    """Return :func:`is_waiting` for the person behind *request*. A "no" is remembered for the session."""
    from app.utils.user_scope import get_current_owner_id

    session = request.scope.get("session")
    if session is None or session.get(SESSION_KEY):
        return False
    try:
        with SessionLocal() as db:
            waiting = is_waiting(db, get_current_owner_id(request))
    except Exception:  # noqa: BLE001 - a page must render without the tour when the database is busy
        logger.debug("Could not check whether the tour is waiting")
        return False
    if not waiting:
        session[SESSION_KEY] = True
    return waiting


def mark_seen(profile: UserProfile) -> None:
    """Note on *profile* that the tour was closed. The caller commits."""
    profile.onboarding_journey_state = json.dumps(  # type: ignore[assignment]
        {**_journey(profile), TOUR_KEY: True}, separators=(",", ":")
    )
