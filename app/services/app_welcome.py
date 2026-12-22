"""The way of an invited member into the app without a password (#1595).

1. The invitation mail offers the app. Its link goes through ``/go/app/<token>``, which notes the first click.
2. A few minutes later a mail brings a one-time code. The app opens the server's sign-in page in its own browser
   window; the code typed there signs the app in. No link opens the app directly, because another app could register
   the same address and catch the sign-in.
3. When a code is used, the member gets the "phone connected" mail with a way to disconnect it.
4. Whoever has not signed in after three days gets one new code, then nothing more.

Christian decided on 2026-12-20 that the mailbox is enough as the only factor here. The phone gets the same limited
rights as one that a Tribe admin connects, see :mod:`app.services.member_app_login`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AppWelcome, TribeInvitation, UserProfile
from app.services.member_app_login import may_connect
from app.services.tribe_invitations import has_no_login

logger = logging.getLogger(__name__)

CODE_LIFETIME = timedelta(minutes=30)
#: Time to install the app before the code arrives.
CODE_DELAY = timedelta(minutes=2)
REMIND_AFTER = timedelta(days=3)
#: A new code can be asked for again after this time.
RESEND_AFTER = timedelta(minutes=2)
#: Without characters that look alike (0/O, 1/I/L). Eight of them are about 40 bits, for 30 minutes.
_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
_CODE_LENGTH = 8
#: Server that the app uses unless somebody types another one.
_DEFAULT_APP_HOST = "app.docuelevate.org"


def is_offered() -> bool:
    """Return whether this instance can bring members into the app."""
    return bool(settings.mobile_app_url and settings.session_secret and settings.qr_login_enabled)


def _keyed_hash(purpose: str, value: str) -> str:
    """Hash with the session secret, so that a copy of the database does not reveal short codes."""
    return hmac.new(str(settings.session_secret).encode(), f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def start(db: Session, invitation: TribeInvitation, locale: str) -> str | None:
    """Return the token of the app link for the invitation mail, or ``None`` when the app is not offered."""
    if not is_offered() or not has_no_login(db, str(invitation.invitee_id)):
        return None
    token = secrets.token_urlsafe(24)
    db.add(AppWelcome(invitation_id=invitation.id, link_hash=_keyed_hash("app-link", token), locale=locale[:10]))
    db.commit()
    return token


def record_click(db: Session, token: str) -> None:
    """Note the first click on the app link."""
    if not is_offered():
        return
    db.query(AppWelcome).filter(
        AppWelcome.link_hash == _keyed_hash("app-link", token), AppWelcome.clicked_at.is_(None)
    ).update({"clicked_at": datetime.now(timezone.utc)}, synchronize_session=False)
    db.commit()


def _invitation_of(db: Session, welcome: AppWelcome) -> TribeInvitation | None:
    """Return the invitation while the member may still come into the app this way."""
    invitation = db.get(TribeInvitation, welcome.invitation_id)
    if (
        invitation is None
        or invitation.revoked_at is not None
        or _utc(invitation.expires_at) <= datetime.now(timezone.utc)
        or not may_connect(
            db, str(invitation.invited_by), str(invitation.tribe_id), str(invitation.invitee_id)
        )  # also covers: has a login by now
    ):
        return None
    return invitation


def send_code(db: Session, welcome: AppWelcome) -> bool:
    """Mail a new code; an older one stops working. Returns whether a mail went out."""
    from app.utils.local_auth import send_app_code_email

    invitation = _invitation_of(db, welcome)
    if invitation is None or not settings.email_host:
        return False
    code = "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_LENGTH))
    now = datetime.now(timezone.utc)
    welcome.code_hash = _keyed_hash("app-code", code)
    welcome.code_expires_at = now + CODE_LIFETIME
    welcome.code_sent_at = now
    db.commit()
    server = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    try:
        send_app_code_email(
            str(invitation.invitee_id),
            f"{code[:4]}-{code[4:]}",
            str(settings.mobile_app_url),
            None if urlparse(server).hostname == _DEFAULT_APP_HOST else server,
            str(welcome.locale),
        )
    except Exception:  # noqa: BLE001 - the member can ask for another code on the sign-in page
        logger.warning("Could not send an app code for invitation %s", invitation.id, exc_info=True)
        return False
    logger.info("[SECURITY] APP_CODE_SENT invitation=%s", invitation.id)
    from app.utils.audit_service import record_event

    record_event(
        db,
        action="app_code_sent",
        user=str(invitation.invitee_id),
        resource_type="user",
        resource_id=str(invitation.invitee_id),
        details={"invitation_id": invitation.id, "invited_by": invitation.invited_by},
    )
    return True


def request_code(db: Session, address: str) -> None:
    """Send a new code to an invited member who asks for one. Says nothing about whether the address is known."""
    if not is_offered():
        return
    welcome = (
        db.query(AppWelcome)
        .join(TribeInvitation, TribeInvitation.id == AppWelcome.invitation_id)
        .filter(func.lower(TribeInvitation.invitee_id) == address.strip().lower(), TribeInvitation.revoked_at.is_(None))
        .order_by(AppWelcome.id.desc())
        .first()
    )
    if welcome is None or welcome.claimed_at is not None:
        return
    if welcome.code_sent_at and _utc(welcome.code_sent_at) > datetime.now(timezone.utc) - RESEND_AFTER:
        return
    send_code(db, welcome)


def claim_code(db: Session, code: str, device_name: str, ip_address: str | None) -> dict[str, Any] | None:
    """Exchange a code for an app token; returns ``None`` when the code is unknown, used or too old."""
    from app.utils.audit_service import record_event
    from app.utils.session_manager import claim_qr_challenge, create_qr_challenge

    plain = "".join(char for char in code.upper() if char.isalnum())
    if not is_offered() or len(plain) != _CODE_LENGTH:
        return None
    now = datetime.now(timezone.utc)
    code_hash = _keyed_hash("app-code", plain)
    welcome = db.query(AppWelcome).filter(AppWelcome.code_hash == code_hash).first()
    if welcome is None or welcome.code_expires_at is None or _utc(welcome.code_expires_at) <= now:
        return None
    invitation = _invitation_of(db, welcome)
    if invitation is None:
        return None
    # One statement: of two attempts at the same moment only one wins.
    used = (
        db.query(AppWelcome)
        .filter(AppWelcome.id == welcome.id, AppWelcome.code_hash == code_hash)
        .update({"code_hash": None, "code_expires_at": None, "claimed_at": now}, synchronize_session=False)
    )
    db.commit()
    if used != 1:
        return None
    # The same way as a QR code from the Tribe admin: same rights, same list of phones, same way to disconnect.
    challenge = create_qr_challenge(
        db,
        str(invitation.invitee_id),
        ip_address,
        created_by=str(invitation.invited_by),
        tribe_id=str(invitation.tribe_id),
    )
    result = claim_qr_challenge(db, str(challenge.challenge_token), device_name=device_name, ip_address=ip_address)
    if result:
        record_event(
            db,
            action="app_code_claimed",
            user=str(invitation.invitee_id),
            resource_type="session",
            ip_address=ip_address,
            details={
                "device_name": device_name,
                "token_id": result["token_id"],
                "invitation_id": invitation.id,
                "invited_by": invitation.invited_by,
            },
            severity="warning",
        )
    return result


def send_due_mails(db: Session) -> dict[str, int]:
    """Send the first code after a click and one reminder. Safe to run twice at the same time."""
    result = {"codes": 0, "reminders": 0}
    if not is_offered() or not settings.email_host:
        return result
    now = datetime.now(timezone.utc)
    waiting = db.query(AppWelcome.id).filter(AppWelcome.claimed_at.is_(None))
    due = {
        "codes": (
            waiting.filter(AppWelcome.clicked_at <= now - CODE_DELAY, AppWelcome.code_sent_at.is_(None)),
            AppWelcome.code_sent_at,
        ),
        "reminders": (
            waiting.filter(AppWelcome.code_sent_at <= now - REMIND_AFTER, AppWelcome.reminded_at.is_(None)),
            AppWelcome.reminded_at,
        ),
    }
    for kind, (query, column) in due.items():
        for (welcome_id,) in query.limit(100).all():
            # Taken first, sent second: a mail is rather missing than sent twice.
            taken = (
                db.query(AppWelcome)
                .filter(AppWelcome.id == welcome_id, column.is_(None))
                .update({column: now}, synchronize_session=False)
            )
            db.commit()
            welcome = db.get(AppWelcome, welcome_id, populate_existing=True)
            if taken == 1 and welcome is not None and send_code(db, welcome):
                result[kind] += 1
    return result


def mail_details(db: Session, invitation: TribeInvitation) -> dict[str, Any]:
    """Return what the invitation mail says to a member whose profile exists already.

    Only the number of waiting documents: senders or titles would show in every mail preview.
    """
    from app.auth import SOCIAL_PROVIDERS
    from app.models import FileRecord
    from app.services.tribe_invitations import CONNECT_PROVIDERS

    owner_id = str(invitation.invitee_id)
    if not has_no_login(db, owner_id):
        return {}
    return {
        "waiting": db.query(FileRecord.id)
        .filter(FileRecord.owner_id == owner_id, FileRecord.is_duplicate.is_(False))
        .count(),
        "providers": [SOCIAL_PROVIDERS[key]["name"] for key in CONNECT_PROVIDERS if key in SOCIAL_PROVIDERS],
    }


def preferred_locale(db: Session, user_id: str, fallback: str) -> str:
    """Return the language of a profile, or *fallback*."""
    return str(db.query(UserProfile.preferred_language).filter(UserProfile.user_id == user_id).scalar() or fallback)


__all__ = ["claim_code", "is_offered", "mail_details", "record_click", "request_code", "send_due_mails", "start"]
