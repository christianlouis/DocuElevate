"""Connect further sign-ins (Google, Microsoft, ...) to the account a person is signed in to, and disconnect them.

A request to connect is kept in the session together with the OAuth ``state`` of the sign-in it started. Only the answer
to exactly that sign-in can connect something; every other sign-in stays a normal sign-in.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import LocalUser, LoginIdentity, UserProfile, UserSession
from app.services.tribe_invitations import has_own_data

logger = logging.getLogger(__name__)

#: Address of the page.
LOGINS_PATH = "/account/logins"
#: Session key of the open request: ``{"provider", "owner", "state", "at"}``.
SESSION_KEY = "login_link"
#: How long a request to connect stays open, in seconds.
MAX_AGE = 600

#: What the page can report, and whether it is good news.
RESULTS = {
    "connected": True,
    "already": True,
    "disconnected": True,
    "other_account": False,
    "has_data": False,
    "one_apple": False,
    "last_login": False,
    "emergency": False,
    "expired": False,
    "failed": False,
}


def result_url(result: str) -> str:
    """Return the page's address with the message *result*, one of :data:`RESULTS`."""
    return f"{LOGINS_PATH}?result={result}"


def is_emergency(user: dict[str, Any]) -> bool:
    """Return whether *user* signed in with a one-time emergency password, which must not open a lasting way in."""
    return user.get("auth_method") == "emergency"


def remember_request(request: Request, provider: str, owner_id: str, authorize_url: str) -> None:
    """Remember that the sign-in at *authorize_url* is meant to be connected to *owner_id*."""
    state = (parse_qs(urlparse(authorize_url).query).get("state") or [""])[0]
    if state:
        request.session[SESSION_KEY] = {
            "provider": provider,
            "owner": owner_id,
            "state": state,
            "at": int(time.time()),
        }


def take_request(request: Request, provider: str) -> dict[str, Any] | None:
    """Return and remove the request to connect that this provider answer belongs to, or ``None``."""
    pending = request.session.get(SESSION_KEY)
    if not isinstance(pending, dict) or pending.get("provider") != provider:
        return None
    if not pending.get("state") or pending["state"] != request.query_params.get("state"):
        return None
    return request.session.pop(SESSION_KEY)


def is_fresh(pending: dict[str, Any]) -> bool:
    """Return whether a request to connect is still young enough."""
    return 0 <= time.time() - int(pending.get("at") or 0) <= MAX_AGE


def refusal(db: Session, owner_id: str, provider: str, subject: str) -> str | None:
    """Return why the sign-in cannot be connected to *owner_id* (a key of :data:`RESULTS`), or ``None``."""
    row = db.query(LoginIdentity).filter_by(provider=provider, subject=subject).first()
    if row is not None:
        return "already" if row.owner_id == owner_id else "other_account"
    if subject == owner_id:
        return "already"
    if provider == "apple" and db.query(LoginIdentity.id).filter_by(provider=provider, owner_id=owner_id).first():
        # Only one Apple grant is kept per account, and deleting the account must be able to revoke it.
        return "one_apple"
    profile = db.query(UserProfile).filter(UserProfile.user_id == subject).first()
    if profile is not None and profile.is_blocked:
        return "other_account"
    if has_own_data(db, subject) or (profile is not None and profile.stripe_customer_id):
        return "has_data"
    return None


def connect(
    db: Session, user: dict[str, Any], owner_id: str, provider: str, subject: str, ip_address: str | None
) -> str:
    """Connect a sign-in to *owner_id* and return the result. The caller proved that the person holds both."""
    from app.utils.session_manager import revoke_all_sessions

    reason = refusal(db, owner_id, provider, subject)
    if reason:
        return reason
    db.add(
        LoginIdentity(
            provider=provider,
            subject=subject,
            owner_id=owner_id,
            username=str(user.get("preferred_username") or "")[:255] or None,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return refusal(db, owner_id, provider, subject) or "failed"
    # An empty account that this sign-in opened before can no longer be reached: close what is still open there.
    revoke_all_sessions(db, subject)
    _record(db, "login_connected", owner_id, provider, ip_address)
    return "connected"


def recently_connected(db: Session, owner_id: str, provider: str) -> bool:
    """Return whether *provider* was connected a moment ago: browsers sometimes send the provider's answer twice."""
    since = datetime.now(timezone.utc) - timedelta(minutes=1)
    return (
        db.query(LoginIdentity.id)
        .filter(
            LoginIdentity.owner_id == owner_id, LoginIdentity.provider == provider, LoginIdentity.created_at >= since
        )
        .first()
        is not None
    )


def connected_logins(db: Session, owner_id: str) -> list[LoginIdentity]:
    """Return the sign-ins connected to *owner_id*, oldest first."""
    return db.query(LoginIdentity).filter_by(owner_id=owner_id).order_by(LoginIdentity.id).all()


def own_provider(user: dict[str, Any]) -> str | None:
    """Return the provider whose sign-in opened this account itself, or ``None``.

    Such a sign-in has no row in the list, because the account carries the provider's own ID. ``login_email`` marks
    a session that a connected sign-in opened.
    """
    from app import auth

    provider = user.get("auth_provider")
    return provider if provider in auth.SOCIAL_PROVIDERS and "login_email" not in user else None


def _other_way_in(db: Session, user: dict[str, Any], owner_id: str, others: list[LoginIdentity]) -> bool:
    """Return whether the person can still sign in without the sign-in that is about to go."""
    from app import auth

    if any(row.provider in auth.SOCIAL_PROVIDERS for row in others):
        return True
    if db.query(LocalUser.id).filter(LocalUser.email == owner_id, LocalUser.is_active.is_(True)).first():
        return True
    # ``login_email`` marks a session that a connected sign-in opened. Any other session proves another way in.
    return "login_email" not in user and not is_emergency(user)


def disconnect(
    db: Session, user: dict[str, Any], owner_id: str, login_id: int, session_token: str | None, ip_address: str | None
) -> tuple[str, str | None]:
    """Disconnect one sign-in and end the other browser sessions. Returns the result and the provider."""
    from app.utils.session_manager import revoke_all_sessions

    # The lock keeps two requests at once from removing the last two ways in.
    rows = db.query(LoginIdentity).filter_by(owner_id=owner_id).order_by(LoginIdentity.id).with_for_update().all()
    row = next((item for item in rows if item.id == login_id), None)
    if row is None:
        db.rollback()
        return "failed", None
    if not _other_way_in(db, user, owner_id, [item for item in rows if item is not row]):
        db.rollback()
        return "last_login", None
    provider = str(row.provider)
    db.delete(row)
    db.commit()
    current = db.query(UserSession.id).filter_by(session_token=session_token, user_id=owner_id).scalar()
    revoke_all_sessions(db, owner_id, except_session_id=current, revoke_api_tokens=False)
    _record(db, "login_disconnected", owner_id, provider, ip_address)
    return "disconnected", provider


def _record(db: Session, action: str, owner_id: str, provider: str, ip_address: str | None) -> None:
    """Write the audit entry. The provider's account ID and address stay out of it."""
    from app.utils.audit_service import record_event

    logger.info("[SECURITY] %s provider=%s", action.upper(), provider)
    record_event(
        db,
        action=action,
        user=owner_id,
        resource_type="user",
        resource_id=owner_id,
        ip_address=ip_address,
        details={"provider": provider},
        severity="warning",
    )


def notify_changed(user: dict[str, Any], owner_id: str, provider_name: str, *, connected: bool, locale: str) -> None:
    """Mail the person that a sign-in was connected or disconnected. Runs after the response and never raises."""
    from app.database import SessionLocal
    from app.utils.local_auth import send_login_changed_email

    if not settings.email_host:
        return
    try:
        with SessionLocal() as db:
            profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
            address = str((profile.contact_email if profile else None) or owner_id)
            locale = str((profile.preferred_language if profile else None) or locale)
        if "@" not in address and "login_email" not in user:
            address = str(user.get("email") or "")
        if "@" not in address:
            return
        base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
        send_login_changed_email(address, provider_name, base + LOGINS_PATH, locale, connected=connected)
    except Exception:  # noqa: BLE001 - the change itself is done
        logger.warning("Could not send the mail about a changed sign-in", exc_info=True)
