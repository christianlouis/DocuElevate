"""Read-only checks for multiple users on a single-user installation."""

from typing import Literal

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.config import settings
from app.models import AuditLog, TribeMembership, UserSession


def owner_mode_warning() -> Literal["multiple_identities", "unavailable"] | None:
    """Check the effective mode without returning account names or Tribe IDs."""
    if settings.multi_user_enabled:
        return None

    from app.database import SessionLocal

    try:
        with SessionLocal() as db:
            # A revoked session still proves a sign-in. Check successful login
            # events separately because OAuth can log an email and store a
            # different subject ID for the same person in the session.
            sessions = db.query(UserSession.user_id).filter(func.trim(UserSession.user_id) != "")
            if sessions.distinct().limit(2).count() == 2:
                return "multiple_identities"

            members = (
                db.query(func.count())
                .select_from(TribeMembership)
                .group_by(TribeMembership.tenant_id, TribeMembership.tribe_id)
                .having(func.count() > 1)
            )
            if members.first() is not None:
                return "multiple_identities"

            logins = db.query(AuditLog.user).filter(
                AuditLog.action == "login",
                func.trim(AuditLog.user).notin_(("", "unknown", "anonymous", "system")),
            )
            if logins.distinct().limit(2).count() == 2:
                return "multiple_identities"
    except SQLAlchemyError:
        # A failed check must neither interrupt startup nor expose SQL details.
        return "unavailable"
    return None
