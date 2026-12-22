"""Connect the app for a Tribe member who has no login of their own (#1626).

A Tribe admin shows a one-time QR code; the phone that scans it is signed in as the member, with the limited scope
``app``. Christian decided this on 2026-12-20: allowed for members without a login only, with limited rights, an
audit entry and a notice mail to the member.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import ApiToken, MobileDevice, QRLoginChallenge, TribeMembership, UserProfile
from app.services.tribe_invitations import has_no_login, tribe_name
from app.utils.token_scopes import APP, READ_SENSITIVE

logger = logging.getLogger(__name__)

#: What the phone may do. The member reads their own documents, so sensitive contents are included; documents of
#: level E stay hidden, as for every limited token.
MEMBER_APP_SCOPES = [APP, READ_SENSITIVE]


def may_connect(db: Session, admin_id: str, tribe_id: str, member_id: str) -> bool:
    """Return whether *admin_id* may sign a phone in as *member_id*.

    The admin must administer the Tribe, the member must belong to it and must not have a login of their own.
    """
    if admin_id == member_id:
        return False
    roles = {
        row.user_id: row.role
        for row in db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id.in_((admin_id, member_id)))
        .all()
    }
    return roles.get(admin_id) == "admin" and member_id in roles and has_no_login(db, member_id)


def connected_devices(db: Session, tribe_id: str, member_id: str) -> list[dict[str, Any]]:
    """Return the phones that admins of this Tribe connected for the member and that are still signed in."""
    rows = (
        db.query(ApiToken, QRLoginChallenge.device_name)
        .join(QRLoginChallenge, QRLoginChallenge.issued_token_id == ApiToken.id)
        .filter(
            QRLoginChallenge.tribe_id == tribe_id,
            QRLoginChallenge.user_id == member_id,
            QRLoginChallenge.created_by.isnot(None),
            ApiToken.owner_id == member_id,
            ApiToken.is_active.is_(True),
        )
        .order_by(ApiToken.id.desc())
        .all()
    )
    return [
        {
            "token_id": token.id,
            "device_name": device_name,
            "connected_at": token.created_at.isoformat() if token.created_at else None,
        }
        for token, device_name in rows
    ]


def disconnect(db: Session, tribe_id: str, member_id: str, token_id: int) -> bool:
    """Sign a phone out that an admin of this Tribe connected; returns ``False`` when there is no such phone."""
    if token_id not in {device["token_id"] for device in connected_devices(db, tribe_id, member_id)}:
        return False
    now = datetime.now(timezone.utc)
    db.query(ApiToken).filter(ApiToken.id == token_id).update({"is_active": False, "revoked_at": now})
    others = (
        db.query(ApiToken.id)
        .filter(ApiToken.owner_id == member_id, ApiToken.is_active.is_(True), ApiToken.name.startswith("Mobile App"))
        .first()
    )
    if others is None:
        # Pushes name documents. Push registrations do not know their token, so they stop with the last phone.
        db.query(MobileDevice).filter(MobileDevice.owner_id == member_id).update({"is_active": False})
    db.commit()
    return True


def _disconnect_proof(token_id: int) -> str:
    return hmac.new(
        str(settings.session_secret).encode(), f"app-disconnect:{token_id}".encode(), hashlib.sha256
    ).hexdigest()


def is_disconnect_proof(token_id: int, proof: str) -> bool:
    """Return whether *proof* comes from the mail about the phone with this token."""
    return bool(settings.session_secret) and hmac.compare_digest(_disconnect_proof(token_id).encode(), proof.encode())


def disconnect_by_mail(db: Session, token_id: int, ip_address: str | None) -> bool:
    """Sign a phone out for the member who got the mail about it. The caller checked the proof."""
    from app.utils.audit_service import record_event

    challenge = db.query(QRLoginChallenge).filter(QRLoginChallenge.issued_token_id == token_id).first()
    if challenge is None or not challenge.tribe_id:
        return False
    member_id = str(challenge.user_id)
    if not disconnect(db, str(challenge.tribe_id), member_id, token_id):
        return False
    record_event(
        db,
        action="member_app_login_revoked",
        user=member_id,
        resource_type="user",
        resource_id=member_id,
        ip_address=ip_address,
        details={"token_id": token_id, "tribe_id": challenge.tribe_id, "by": "mail"},
        severity="warning",
    )
    return True


def notify_member(
    member_id: str,
    admin_id: str,
    tribe_id: str,
    device_name: str,
    fallback_locale: str,
    *,
    token_id: int | None = None,
    by_code: bool = False,
) -> None:
    """Mail the member that a phone was connected. Runs after the response and never raises.

    ``by_code``: the phone was connected with the code from the mail (#1595), not by the admin.
    """
    from app.database import SessionLocal
    from app.utils.local_auth import send_app_connected_email

    if not settings.email_host:
        return
    try:
        with SessionLocal() as db:
            profiles = {
                row.user_id: row
                for row in db.query(UserProfile).filter(UserProfile.user_id.in_((member_id, admin_id))).all()
            }
            member, admin = profiles.get(member_id), profiles.get(admin_id)
            # Never the address of a Google or Apple sign-in: only what the profile says.
            address = str((member.contact_email if member else None) or member_id)
            if "@" not in address:
                return
            admin_name = str((admin.display_name if admin else None) or admin_id)
            locale = str((member.preferred_language if member else None) or fallback_locale)
            tribe = tribe_name(db, tribe_id)
        base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
        stop_url = (
            f"{base}/app-login/disconnect/{token_id}/{_disconnect_proof(token_id)}"
            if token_id and settings.session_secret
            else None
        )
        send_app_connected_email(address, admin_name, tribe, device_name, locale, stop_url=stop_url, by_code=by_code)
    except Exception:  # noqa: BLE001 - the phone is connected already
        logger.warning("Could not send the notice about a connected phone", exc_info=True)
