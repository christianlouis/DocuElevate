"""Who may create an account on their own (#1507): the switches, invitation codes and invited people.

Nothing here lets anybody in who has an account already. It only decides about accounts that do not exist yet.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import TribeInvitation, UserProfile
from app.services.tribe_invitations import SESSION_KEY, find_open_invitation, identity_values, is_addressed_to

logger = logging.getLogger(__name__)

#: Session entry with the hash of the invitation code a visitor entered.
CODE_KEY = "signup_code"


def _codes() -> list[str]:
    raw = settings.signup_invite_codes
    return [code for part in raw.split(",") if (code := part.strip())] if isinstance(raw, str) else []


def _digest(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def code_required() -> bool:
    """Return whether new accounts need an invitation code."""
    return bool(_codes())


def _is_listed(digest: str) -> bool:
    # Every code is compared, so the time does not tell which one was close.
    return any([hmac.compare_digest(digest.encode(), _digest(code).encode()) for code in _codes()])


def remember_code(request: Request, code: str) -> bool:
    """Keep a valid invitation *code* for this browser. Returns whether it was valid."""
    digest = _digest(code)
    if not _is_listed(digest):
        logger.warning("[SECURITY] SIGNUP_CODE_REJECTED")
        return False
    request.session[CODE_KEY] = digest
    return True


def has_code(request: Request, code: str | None = None) -> bool:
    """Return whether no code is needed, or *code* or the one entered before is still on the list."""
    if not code_required():
        return True
    entered = _digest(code) if code else request.session.get(CODE_KEY)
    return isinstance(entered, str) and _is_listed(entered)


def opened_invitation(request: Request, db: Session) -> TribeInvitation | None:
    """Return the Tribe invitation this visitor opened before, while it can still be accepted."""
    pending = request.session.get(SESSION_KEY)
    return find_open_invitation(db, str(pending.get("token") or "")) if isinstance(pending, dict) else None


def is_invited(request: Request, db: Session, identities: set[str]) -> bool:
    """Return whether a Tribe admin invited this person.

    That is: an open invitation names one of *identities*, or the visitor came from the link in an invitation mail,
    which also counts for a sign-in with another address.
    """
    if not identities:
        return False
    if opened_invitation(request, db) is not None and request.session[SESSION_KEY].get("by_mail"):
        return True
    return (
        db.query(TribeInvitation.id)
        .filter(
            func.lower(TribeInvitation.invitee_id).in_(identities),
            TribeInvitation.accepted_at.is_(None),
            TribeInvitation.revoked_at.is_(None),
            TribeInvitation.expires_at > datetime.now(timezone.utc),
        )
        .first()
        is not None
    )


def invitation_token_for(request: Request, db: Session, email: str) -> str | None:
    """Return the token of the opened invitation when it is addressed to *email*, for the link in the first mail."""
    invitation = opened_invitation(request, db)
    if invitation is None or not is_addressed_to(invitation, {email.strip().casefold()}):
        return None
    return str(request.session[SESSION_KEY]["token"])


def social_refusal(request: Request, db: Session, user_data: dict[str, Any], owner_id: str) -> str | None:
    """Return why a provider sign-in may not create a new account (a translation key), or ``None`` when it may go on.

    Existing accounts and invited people always get in.
    """
    allowed = settings.allow_social_signup is not False
    if allowed and has_code(request):
        return None
    if db.query(UserProfile.id).filter(UserProfile.user_id == owner_id).first() is not None:
        return None
    if is_invited(request, db, identity_values(user_data)):
        return None
    logger.warning("[SECURITY] SOCIAL_SIGNUP_REFUSED reason=%s", "code" if allowed else "closed")
    return "auth.signup_code_first" if allowed else "auth.signup_no_account"
