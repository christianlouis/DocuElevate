"""Tribe invitations: look up, accept, and give a profile without a login its first login (#1593, #1594).

The link in the invitation mail carries a proof that it came by mail (``?m=``). A Tribe admin also sees the link, but
without that proof. Only a link with the proof shows that somebody reads the invited mailbox, so only such a link may
connect a new login to an existing profile, or be accepted by a login with a different address.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    FileRecord,
    LocalUser,
    LoginIdentity,
    Tribe,
    TribeInvitation,
    TribeMembership,
    UserIntegration,
    UserProfile,
    UserSession,
)
from app.utils.tribe_scope import personal_tribe_id

logger = logging.getLogger(__name__)

#: Session key of the invitation a visitor opened: ``{"token": str, "by_mail": bool, "connect": bool}``.
SESSION_KEY = "pending_invite"
#: Where the invitation page lives. The page itself has no token in its address.
INVITE_PATH = "/invite"
#: Providers whose sign-in can be connected to an existing profile.
CONNECT_PROVIDERS = ("google", "apple")


def hash_token(token: str) -> str:
    """Return the stored form of an invitation token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def mail_proof(token: str) -> str | None:
    """Return the proof that only the invitation mail carries, or ``None`` without a session secret."""
    secret = settings.session_secret
    if not secret:
        return None
    return hmac.new(secret.encode("utf-8"), f"invite-mail:{token}".encode(), hashlib.sha256).hexdigest()


def is_mail_proof(token: str, proof: str | None) -> bool:
    """Return whether *proof* is the mail proof of *token*."""
    expected = mail_proof(token)
    return bool(expected and proof and hmac.compare_digest(expected.encode(), proof.encode()))


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def find_open_invitation(db: Session, token: str) -> TribeInvitation | None:
    """Return the invitation of *token* while it can still be accepted."""
    invitation = db.query(TribeInvitation).filter(TribeInvitation.token_hash == hash_token(token)).first()
    if (
        invitation is None
        or invitation.accepted_at is not None
        or invitation.revoked_at is not None
        or _as_utc(invitation.expires_at) <= datetime.now(timezone.utc)
    ):
        return None
    return invitation


def identity_values(user: dict[str, Any] | None) -> set[str]:
    """Return the names under which a signed-in user may be invited."""
    if not isinstance(user, dict):
        return set()
    return {
        str(value).strip().casefold()
        for key in ("sub", "preferred_username", "email", "id")
        if (value := user.get(key)) is not None and str(value).strip()
    }


def is_addressed_to(invitation: TribeInvitation, identities: set[str]) -> bool:
    """Return whether one of *identities* is the invited person."""
    return invitation.invitee_id.strip().casefold() in identities


def accept(db: Session, invitation: TribeInvitation, user_id: str) -> TribeMembership:
    """Accept *invitation* for *user_id*; an existing membership keeps its role. The caller checked who may accept."""
    membership = (
        db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == invitation.tribe_id, TribeMembership.user_id == user_id)
        .first()
    )
    if membership is None:
        membership = TribeMembership(
            tenant_id=invitation.tenant_id,
            tribe_id=invitation.tribe_id,
            user_id=user_id,
            role=invitation.role,
        )
        db.add(membership)
    invitation.accepted_by = user_id
    invitation.accepted_at = datetime.now(timezone.utc)
    db.commit()
    return membership


# ---------------------------------------------------------------------------
# Profiles without a login
# ---------------------------------------------------------------------------


def profiles_without_login(db: Session, user_ids: list[str]) -> set[str]:
    """Return those of *user_ids* that have a profile but no way to sign in and never signed in.

    That is: a ``UserProfile`` without local account, without connected login and without any browser session.
    App tokens do not count, because a Tribe admin can connect the app for such a member (#1626).
    """
    if not user_ids:
        return set()
    found = {row[0] for row in db.query(UserProfile.user_id).filter(UserProfile.user_id.in_(user_ids))}
    for column in (LocalUser.email, LoginIdentity.owner_id, UserSession.user_id):
        if not found:
            break
        found -= {row[0] for row in db.query(column).filter(column.in_(found)).distinct()}
    return found


def has_no_login(db: Session, user_id: str) -> bool:
    """Return whether *user_id* exists only as a profile."""
    return user_id in profiles_without_login(db, [user_id])


def has_own_data(db: Session, user_id: str) -> bool:
    """Return whether an account already holds something that connecting it elsewhere would hide."""
    if db.query(FileRecord.id).filter(FileRecord.owner_id == user_id).first():
        return True
    if db.query(UserIntegration.id).filter(UserIntegration.owner_id == user_id).first():
        return True
    memberships = db.query(TribeMembership).filter(TribeMembership.user_id == user_id).all()
    return any(row.tribe_id != personal_tribe_id(user_id, row.tenant_id) for row in memberships)


def signed_in_as_profile(db: Session, user_data: dict[str, Any], provider: str) -> dict[str, Any]:
    """Return *user_data* as the profile its login is connected to, or unchanged when it is not connected."""
    subject = user_data.get("sub")
    if not subject:
        return user_data
    row = (
        db.query(LoginIdentity)
        .filter(LoginIdentity.provider == provider, LoginIdentity.subject == str(subject))
        .first()
    )
    if row is None:
        return user_data
    return _as_profile(db, user_data, str(row.owner_id), str(row.username) if row.username else None)


def _as_profile(db: Session, user_data: dict[str, Any], owner_id: str, username: str | None = None) -> dict[str, Any]:
    name = db.query(UserProfile.display_name).filter(UserProfile.user_id == owner_id).scalar()
    result = {**user_data, "sub": owner_id, "id": owner_id, "preferred_username": username or owner_id}
    result["login_email"] = user_data.get("email")
    if "@" in owner_id:
        result["email"] = owner_id
    if name:
        result["name"] = name
    return result


def connect_login(request: Request, db: Session, user_data: dict[str, Any], provider: str) -> dict[str, Any]:
    """Connect a first provider sign-in to the invited profile, when the visitor asked for it on the invitation page.

    Returns the user as that profile, or *user_data* unchanged when nothing may be connected: no mail proof, the
    invitation is no longer open, the profile has a login already, or the provider account already holds own data.
    """
    pending = request.session.get(SESSION_KEY)
    subject = str(user_data.get("sub") or "")
    if not isinstance(pending, dict) or not pending.pop("connect", False) or not pending.get("by_mail") or not subject:
        return user_data
    request.session[SESSION_KEY] = pending
    invitation = find_open_invitation(db, str(pending.get("token") or ""))
    if provider not in CONNECT_PROVIDERS or invitation is None:
        return user_data
    owner_id = str(invitation.invitee_id)
    if not has_no_login(db, owner_id) or has_own_data(db, subject):
        return user_data

    from app.middleware.audit_log import get_client_ip
    from app.utils.audit_service import record_event

    db.add(LoginIdentity(provider=provider, subject=subject, owner_id=owner_id))
    db.commit()
    logger.info("[SECURITY] LOGIN_CONNECTED provider=%s invitation=%s", provider, invitation.id)
    record_event(
        db,
        action="login_connected",
        user=owner_id,
        resource_type="user",
        resource_id=owner_id,
        ip_address=get_client_ip(request),
        details={"provider": provider, "invitation_id": invitation.id, "invited_by": invitation.invited_by},
        severity="warning",
    )
    return _as_profile(db, user_data, owner_id)


def finish_pending_invitation(request: Request, db: Session) -> None:
    """After a sign-in: accept the invitation the visitor opened before, or bring them back to its page.

    Never raises, so an invitation cannot break a sign-in.
    """
    pending = request.session.get(SESSION_KEY)
    if not isinstance(pending, dict):
        return
    from app.utils.user_scope import _owner_id_from_user

    try:
        user = request.session.get("user")
        user_id = _owner_id_from_user(user) if isinstance(user, dict) else None
        invitation = find_open_invitation(db, str(pending.get("token") or ""))
        if user_id and invitation is not None and is_addressed_to(invitation, identity_values(user)):
            accept(db, invitation, user_id)
            request.session.pop(SESSION_KEY, None)
            return
    except Exception:  # noqa: BLE001 - the sign-in itself succeeded
        db.rollback()
        logger.warning("Could not accept a Tribe invitation after sign-in", exc_info=True)
    # Another address, expired or withdrawn: the page explains it without saying which.
    request.session["redirect_after_login"] = INVITE_PATH


def tribe_joined_as_guest(db: Session, user_id: str | None) -> Tribe | None:
    """Return the shared Tribe that *user_id* was brought into by someone else, or ``None``.

    That is a Tribe whose invitation the person accepted, or one where an admin added them as a member. Whoever
    created a Tribe is its admin without an invitation and set it up themselves. The newest Tribe wins.
    """
    if not user_id:
        return None
    rows = (
        db.query(TribeMembership, Tribe)
        .join(Tribe, Tribe.id == TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == user_id)
        .order_by(TribeMembership.id.desc())
        .all()
    )
    shared = [(member, tribe) for member, tribe in rows if tribe.id != personal_tribe_id(user_id, tribe.tenant_id)]
    if not shared:
        return None
    accepted = {
        row[0] for row in db.query(TribeInvitation.tribe_id).filter(TribeInvitation.accepted_by == user_id).all()
    }
    return next((tribe for member, tribe in shared if member.role != "admin" or tribe.id in accepted), None)


def tribe_name(db: Session, tribe_id: str) -> str:
    """Return the name of a Tribe for display."""
    return db.query(Tribe.name).filter(Tribe.id == tribe_id).scalar() or ""
