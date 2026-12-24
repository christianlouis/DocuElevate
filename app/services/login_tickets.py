"""Started sign-in steps that work once (#1710).

The session cookie is signed, but the browser keeps it, so an old copy can be sent again. Whatever must work only once,
such as a passkey challenge or a password that still waits for the second factor, therefore lives in the database.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models import LoginTicket

VALID_FOR = timedelta(minutes=10)
#: Wrong codes a started sign-in survives. After that the password has to be entered again.
MAX_ATTEMPTS = 5

SECOND_FACTOR = "second_factor"
PASSKEY_LOGIN = "passkey_login"
PASSKEY_NEW = "passkey_new"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue(db: Session, purpose: str, local_user_id: int | None = None, payload: dict[str, Any] | None = None) -> str:
    """Store a new ticket and return its token. Expired tickets are removed on the way."""
    now = datetime.now(timezone.utc)
    token = secrets.token_urlsafe(32)
    db.query(LoginTicket).filter(LoginTicket.expires_at < now).delete(synchronize_session=False)
    db.add(
        LoginTicket(
            token_hash=_hash(token),
            purpose=purpose,
            local_user_id=local_user_id,
            payload=json.dumps(payload) if payload is not None else None,
            expires_at=now + VALID_FOR,
        )
    )
    db.commit()
    return token


def find(db: Session, token: object, purpose: str) -> LoginTicket | None:
    """Return the open ticket of *token*, or ``None`` when it is unknown, too old or used up."""
    if not isinstance(token, str) or not token:
        return None
    return (
        db.query(LoginTicket)
        .filter(
            LoginTicket.token_hash == _hash(token),
            LoginTicket.purpose == purpose,
            LoginTicket.expires_at >= datetime.now(timezone.utc),
            LoginTicket.attempts < MAX_ATTEMPTS,
        )
        .first()
    )


def count_attempt(db: Session, ticket: LoginTicket) -> bool:
    """Count one attempt before the code is checked. ``False`` when none is left, also for attempts in parallel."""
    counted = (
        db.query(LoginTicket)
        .filter(LoginTicket.id == ticket.id, LoginTicket.attempts < MAX_ATTEMPTS)
        .update({LoginTicket.attempts: LoginTicket.attempts + 1}, synchronize_session=False)
    )
    db.commit()
    return counted == 1


def use_up(db: Session, ticket: LoginTicket) -> bool:
    """Remove the ticket. Of two attempts at the same moment only one gets ``True``."""
    removed = db.query(LoginTicket).filter(LoginTicket.id == ticket.id).delete(synchronize_session=False)
    db.commit()
    return removed == 1


def claim(db: Session, token: object, purpose: str, local_user_id: int | None = None) -> dict[str, Any] | None:
    """Use a ticket up and return its payload, or ``None`` when it does not fit."""
    ticket = find(db, token, purpose)
    if ticket is None or ticket.local_user_id != local_user_id:
        return None
    payload = json.loads(str(ticket.payload or "{}"))
    return payload if use_up(db, ticket) else None
