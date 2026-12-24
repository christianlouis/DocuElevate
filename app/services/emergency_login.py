"""One-time sign-in for the operator while single sign-on is unreachable (#1827).

``docuelevate emergency-login`` runs in a shell of the application. It creates a password that works once, for a few
minutes, for one existing admin. The normal sign-in form accepts it, so there is no additional page or route.

Only Redis holds the pending password, as a keyed hash that expires on its own. It therefore never becomes part of a
database backup. The entry is signed with ``SESSION_SECRET``: write access to Redis alone cannot create one.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import redis
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AuditLog, FileRecord, LocalUser, UserProfile
from app.services.account_deletion import deletion_blocked

logger = logging.getLogger(__name__)

PREFIX = "emergency-"
VALID_MINUTES = 15
SESSION_HOURS = 8
ISSUED = "emergency_login.issued"
USED = "emergency_login.used"
_KEY = "docuelevate:emergency-login:"


class EmergencyLoginError(Exception):
    """No password can be issued. ``code`` names the reason (translation key ``cli.emergency_<code>``)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class AdminAccount:
    """An account that signs in as an admin. ``owner_id`` is what its documents are stored under."""

    owner_id: str
    name: str
    email: str
    documents: int


def _redis() -> redis.Redis:
    return redis.Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3)


def _digest(purpose: str, *parts: str) -> str:
    if not settings.session_secret:
        raise EmergencyLoginError("no_secret")
    message = json.dumps([purpose, *parts]).encode()
    return hmac.new(str(settings.session_secret).encode(), message, hashlib.sha256).hexdigest()


def admin_accounts(db: Session) -> list[AdminAccount]:
    """Return the accounts that can get an emergency password.

    The rights of single sign-on users come from their group at the provider and are not stored. Their profile gets
    ``is_complimentary`` at every sign-in as admin, so that is the mark to go by. An operator can also set it by hand
    for others; the command therefore names the account and asks first.
    """
    local = {str(user.email): user for user in db.query(LocalUser)}
    profiles = {str(profile.user_id): profile for profile in db.query(UserProfile)}
    owners = {owner for owner, user in local.items() if user.is_admin and user.is_active}
    owners |= {owner for owner, profile in profiles.items() if profile.is_complimentary and owner not in local}
    accounts = []
    for owner in sorted(owners):
        profile = profiles.get(owner)
        if (profile is not None and profile.is_blocked) or deletion_blocked(db, owner):
            continue
        documents = db.query(func.count(FileRecord.id)).filter(FileRecord.owner_id == owner).scalar() or 0
        email = str((profile.contact_email if profile else None) or (owner if "@" in owner else ""))
        name = str((profile.display_name if profile else None) or email or owner)
        accounts.append(AdminAccount(owner, name, email, int(documents)))
    return accounts


def find_admin(db: Session, account: str) -> AdminAccount:
    """Return the one admin whose id or mail address is *account*."""
    wanted = account.strip().casefold()
    found = [a for a in admin_accounts(db) if wanted and wanted in (a.owner_id.casefold(), a.email.casefold())]
    if len(found) != 1:
        raise EmergencyLoginError("unknown_account" if not found else "ambiguous_account")
    return found[0]


def issue(db: Session, account: AdminAccount) -> str:
    """Create a one-time password for *account*, valid for ``VALID_MINUTES``, and record that in the audit log."""
    from app.utils.audit_service import record_event

    if not settings.auth_enabled:
        raise EmergencyLoginError("auth_disabled")
    password = PREFIX + secrets.token_urlsafe(24)
    expires = str(int(time.time()) + VALID_MINUTES * 60)
    entry = {
        "owner": account.owner_id,
        "expires": expires,
        "signature": _digest("entry", password, account.owner_id, expires),
    }
    try:
        client = _redis()
        client.ping()
    except redis.RedisError as exc:
        raise EmergencyLoginError("no_redis") from exc
    # First the record, then the password: there is never one without a trace.
    record_event(
        db,
        action=ISSUED,
        user="operator",
        resource_type="user",
        resource_id=account.owner_id,
        details={"valid_minutes": VALID_MINUTES},
        severity="critical",
    )
    try:
        client.set(_KEY + _digest("key", password), json.dumps(entry), ex=VALID_MINUTES * 60)
    except redis.RedisError as exc:
        raise EmergencyLoginError("no_redis") from exc
    logger.warning("[SECURITY] EMERGENCY_LOGIN_ISSUED valid_minutes=%d", VALID_MINUTES)
    return password


def claim(db: Session, username: str, password: str) -> dict[str, Any] | None:
    """Use up an emergency password and return the session user, or ``None`` when it does not fit.

    The account is checked again, so an admin who was blocked or deleted in the meantime stays out.
    """
    if not password.startswith(PREFIX):
        return None
    try:
        key = _KEY + _digest("key", password)
        client = _redis()
        raw = client.get(key)
        if not isinstance(raw, str):
            return None
        entry = json.loads(raw)
        owner, expires = str(entry["owner"]), str(entry["expires"])
        genuine = hmac.compare_digest(_digest("entry", password, owner, expires), str(entry["signature"]))
        if not genuine or int(expires) < time.time():
            return None
        account = find_admin(db, username)
        # Deleting is the claim: of two simultaneous attempts only one removes the key.
        if account.owner_id != owner or client.delete(key) != 1:
            return None
    except (redis.RedisError, EmergencyLoginError, KeyError, TypeError, ValueError) as exc:
        logger.warning("[SECURITY] EMERGENCY_LOGIN_REFUSED reason=%s", type(exc).__name__)
        return None
    local = db.query(LocalUser).filter(LocalUser.email == owner).first()
    return {
        "sub": owner,
        "id": owner,
        "email": account.email or owner,
        "preferred_username": str(local.username) if local else owner,
        "name": account.name,
        "picture": "/static/images/default-avatar.svg",
        "is_admin": True,
        "auth_method": "emergency",
    }


def open_session(db: Session, user: dict[str, Any], ip_address: str | None, user_agent: str | None) -> str:
    """Record the use, create a session of ``SESSION_HOURS`` and return its token. Raises when either fails."""
    from app.utils.audit_service import record_event
    from app.utils.session_manager import create_session

    record_event(
        db,
        action=USED,
        user=str(user["preferred_username"]),
        resource_type="user",
        resource_id=str(user["sub"]),
        ip_address=ip_address,
        severity="critical",
    )
    session = create_session(db, user_id=str(user["sub"]), ip_address=ip_address, user_agent=user_agent)
    session.expires_at = datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)  # type: ignore[assignment]
    token = str(session.session_token)
    db.commit()
    logger.warning("[SECURITY] EMERGENCY_LOGIN_USED")
    return token


def recent_count(db: Session, days: int = 7) -> int:
    """Return how many emergency passwords were created or used in the last *days* days."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    return (
        db.query(func.count(AuditLog.id))
        .filter(or_(AuditLog.action == ISSUED, AuditLog.action == USED), AuditLog.timestamp >= since)
        .scalar()
        or 0
    )


def notify_used(name: str, ip_address: str | None) -> None:
    """Tell the operator's notification targets. Runs after the response, because they may be unreachable."""
    from app.utils.notification import send_notification

    send_notification(
        title="Emergency sign-in used",
        message=(
            f"{name} signed in with a one-time emergency password from {ip_address or 'an unknown address'}. "
            "If that was not you, somebody has access to a shell of the application. See the audit log."
        ),
        notification_type="warning",
        tags=["security", "login"],
    )
