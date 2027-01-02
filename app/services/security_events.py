"""Write down sign-ins and changes that matter for security.

Nothing is judged or sent here: :mod:`app.services.security_alerts` looks at new events every few seconds. Events are
written even while the warnings are switched off, so that the devices of everyday use are known when they are
switched on. An event never holds a secret, and a failure here never stops a sign-in.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import secrets
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import event, func, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapper, Session
from starlette.requests import Request

from app.config import settings
from app.middleware.audit_log import get_client_ip
from app.middleware.request_origin import DEVICE_COOKIE, NEW_DEVICE_KEY, current_request
from app.models import LocalUser, LoginDevice, SecurityEvent, UserSession

logger = logging.getLogger(__name__)

LOGIN = "login"
LOGIN_FAILED = "login_failed"
ACCOUNT_CREATED = "account_created"
ADMIN_GRANTED = "admin_granted"
SETTING_CHANGED = "setting_changed"
BACKUP_LIST = "backup_list"
BACKUP_DOWNLOAD = "backup_download"
BACKUP_RESTORE = "backup_restore"
DATABASE_COPY = "database_copy"

_COOKIE_VALUE = re.compile(r"[A-Za-z0-9_-]{32,64}")

# Settings that decide who gets in, where data is sent, and whether anybody hears about it.
_WATCHED = {
    "auth_enabled",
    "multi_user_enabled",
    "admin_username",
    "admin_group_name",
    "admin_requires_sso",
    "authentik_client_id",
    "allow_local_signup",
    "allow_social_signup",
    "security_alerts_enabled",
    "security_alert_failed_logins",
    "backup_remote_destination",
    "backup_remote_folder",
    "cors_allowed_origins",
}
_ADDRESS_ENDINGS = ("_url", "_urls", "_endpoint", "_host", "_hostname")
# Renewed by the service itself whenever a storage is connected.
_UNWATCHED_ENDINGS = ("_refresh_token",)
# Changing one of these could silence the warning about the change itself.
_ALARM_SETTINGS = {"security_alerts_enabled", "notification_urls"}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def known_device_hash(request: Request) -> str | None:
    """Return the stored form of the cookie that marks this browser, if it has one."""
    value = request.cookies.get(DEVICE_COOKIE)
    return _hash(value) if value and _COOKIE_VALUE.fullmatch(value) else None


def address_host(url: str | None) -> str:
    """Return only the host name of an address. Addresses can hold passwords and tokens."""
    try:
        text = str(url or "").strip()
        return (urlsplit(text if "://" in text else f"//{text}").hostname or "")[:255]
    except ValueError:
        return ""


def _device_info(request: Request) -> str | None:
    from app.utils.session_manager import _parse_device_info

    return _parse_device_info(request.headers.get("user-agent"))


def _signed_in(request: Request) -> dict[str, Any]:
    """Return the user of this request, only to name them. Never use this for a decision about access."""
    user = request.scope.get("session", {}).get("user")
    if not isinstance(user, dict):
        user = request.scope.get("state", {}).get("api_token_user")
    return user if isinstance(user, dict) else {}


def _values(kind: str, request: Request | None, user: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the columns of an event: who, when, how and from where."""
    from app.utils.user_scope import _owner_id_from_user

    values: dict[str, Any] = {"kind": kind, "created_at": _now(), "is_admin": False, "known_device": False}
    if request is None:
        return values
    user = _signed_in(request) if user is None else user
    owner_id = _owner_id_from_user(user)
    name = user.get("preferred_username") or user.get("email") or owner_id
    return values | {
        "owner_id": str(owner_id) if owner_id else None,
        "actor": str(name)[:255] if name else None,
        "is_admin": bool(user.get("is_admin")),
        "ip_address": get_client_ip(request)[:64],
        "device_info": _device_info(request),
    }


def _remember_device(db: Session, request: Request, owner_id: str) -> bool:
    """Return whether this browser signed in to this account before, and remember it. The caller commits."""
    now = _now()
    device_hash = known_device_hash(request)
    if device_hash:
        device = db.query(LoginDevice).filter_by(owner_id=owner_id, device_hash=device_hash).first()
        if device is not None:
            device.last_seen_at = now  # type: ignore[assignment]
            return True
    else:
        value = secrets.token_urlsafe(32)
        request.scope.get(NEW_DEVICE_KEY, {})["value"] = value
        device_hash = _hash(value)
    db.add(
        LoginDevice(
            owner_id=owner_id,
            device_hash=device_hash,
            device_info=_device_info(request),
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    return False


def note_login(db: Session, request: Request, user: dict[str, Any] | None, method: str) -> None:
    """Write down that *user* signed in just now. Commits and never raises."""
    try:
        values = _values(LOGIN, request, user or {})
        owner_id = values["owner_id"]
        if owner_id is None:
            return
        # Nothing to compare with: a new account is not "a new device".
        before = (
            db.query(LoginDevice.id).filter(LoginDevice.owner_id == owner_id).first() is not None
            or db.query(func.count(UserSession.id)).filter(UserSession.user_id == owner_id).scalar() > 1
        )
        known = _remember_device(db, request, owner_id)
        details = {"first": not before, "builtin": (user or {}).get("id") == "admin"}
        db.add(SecurityEvent(**values | {"known_device": known, "method": method[:64], "details": json.dumps(details)}))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Could not write down a sign-in", exc_info=True)


def note_app_login(db: Session, request: Request, owner_id: str, device_name: str) -> None:
    """Write down that a phone was connected with a QR code. Commits and never raises."""
    try:
        values = _values(LOGIN, request, {"sub": owner_id})
        values |= {"method": "qr", "device_info": device_name[:255], "details": json.dumps({"first": False})}
        db.add(SecurityEvent(**values))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Could not write down that an app was connected", exc_info=True)


def note_failed_login(db: Session, request: Request, username: str, method: str) -> None:
    """Write down a failed sign-in. Commits and never raises.

    The name is kept only if there is such an account: people also type their password into the wrong field.
    """
    try:
        name = str(username or "").strip().lower()
        account = (
            db.query(LocalUser).filter((func.lower(LocalUser.email) == name) | (func.lower(LocalUser.username) == name))
        ).first()
        values = _values(LOGIN_FAILED, request, {})
        if account is not None:
            values |= {"owner_id": str(account.email), "actor": str(account.username)}
            values["is_admin"] = bool(account.is_admin)
        elif settings.admin_username and name == settings.admin_username.lower():
            values |= {"owner_id": settings.admin_username, "actor": settings.admin_username, "is_admin": True}
        db.add(SecurityEvent(**values, method=method[:64]))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Could not write down a failed sign-in", exc_info=True)


def note_admin_action(db: Session, request: Request, kind: str, *, name: str | None = None) -> None:
    """Write down an action on database backups. Commits and never raises."""
    try:
        values = _values(kind, request)
        device_hash = known_device_hash(request)
        if device_hash and values.get("owner_id"):
            # A browser counts as known here only after a week, so that an intruder's new one does not.
            values["known_device"] = (
                db.query(LoginDevice.id)
                .filter(
                    LoginDevice.owner_id == values["owner_id"],
                    LoginDevice.device_hash == device_hash,
                    LoginDevice.first_seen_at < _now() - dt.timedelta(days=7),
                )
                .first()
                is not None
            )
        db.add(SecurityEvent(**values, details=json.dumps({"name": name} if name else {})))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Could not write down an action on backups", exc_info=True)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def is_watched(key: str, sensitive: bool) -> bool:
    """Return whether a change of this setting is worth a warning."""
    if key.startswith("_") or key.endswith(_UNWATCHED_ENDINGS):
        return False
    return sensitive or key in _WATCHED or key.endswith(_ADDRESS_ENDINGS) or key.startswith("social_auth_")


def _plain(value: str | None, sensitive: bool) -> str | None:
    if value is None or not sensitive:
        return value
    from app.utils.encryption import decrypt_value

    return decrypt_value(value)


def note_setting_change(
    db: Session, key: str, old_stored: str | None, new: str | None, changed_by: str, sensitive: bool
) -> Callable[[], None]:
    """Add an event for a changed security setting to the caller's transaction.

    Args:
        db: The session in which the setting is saved; the caller commits.
        key: Name of the setting.
        old_stored: The old value as stored, or ``None`` when the value came from the environment.
        new: The new value in plain text, or ``None`` when the setting is deleted.
        changed_by: Name for the case that no person is signed in.
        sensitive: Whether the value is a secret.

    Returns:
        What to call after the commit. It sends the warning at once when the change could silence it.
    """
    try:
        if not is_watched(key, sensitive):
            return _nothing
        current = getattr(settings, key, None)
        old = _plain(old_stored, sensitive) if old_stored is not None else None if current is None else str(current)
        before, after = (old or "").strip(), (new or "").strip()
        if before == after or (not sensitive and before.lower() == after.lower()):
            return _nothing
        details: dict[str, Any] = {"setting": key}
        if key.endswith(_ADDRESS_ENDINGS) and not sensitive:
            details["host"] = address_host(new)
        request = current_request.get()
        values = _values(SETTING_CHANGED, request)
        if request is None:  # a command on the server; over the website "nobody signed in" is the point
            values["actor"] = str(changed_by)[:255]
        db.add(SecurityEvent(**values, details=json.dumps(details)))
        if key in _ALARM_SETTINGS and settings.security_alerts_enabled:
            return _last_warning(key, values.get("actor"), values.get("ip_address"))
    except Exception:
        logger.warning("Could not write down the change of a security setting", exc_info=True)
    return _nothing


def _nothing() -> None:
    """Do nothing after the commit."""


def _last_warning(key: str, actor: str | None, ip_address: str | None) -> Callable[[], None]:
    """Return a function that warns over the addresses that were set before the change."""
    from app.utils.i18n import translate

    urls = list(settings.notification_urls or [])
    locale = settings.default_document_language
    actor = actor or translate("security_alert.nobody", locale)
    title = translate("security_alert.silenced_title", locale)
    body = translate("security_alert.silenced_body", locale, setting=key.upper(), actor=actor, ip=ip_address or "?")

    def send() -> None:
        from app.utils.notification import notify_over

        if urls:
            threading.Thread(target=notify_over, args=(urls, title, body), daemon=True).start()

    return send


# ---------------------------------------------------------------------------
# Accounts: every way to create one goes through the table, so the table tells
# ---------------------------------------------------------------------------


def _note_account(connection: Connection, kind: str, account: LocalUser) -> None:
    try:
        values = _values(kind, current_request.get())
        details = {"account": str(account.username), "admin": bool(account.is_admin)}
        # An own savepoint: a failure here must not spoil the transaction that creates the account.
        with connection.begin_nested():
            connection.execute(SecurityEvent.__table__.insert().values(**values, details=json.dumps(details)))  # type: ignore[attr-defined]
    except Exception:
        logger.warning("Could not write down a change of accounts", exc_info=True)


@event.listens_for(LocalUser, "after_insert")
def _account_created(_mapper: Mapper[Any], connection: Connection, account: LocalUser) -> None:
    _note_account(connection, ACCOUNT_CREATED, account)


@event.listens_for(LocalUser, "after_update")
def _account_changed(_mapper: Mapper[Any], connection: Connection, account: LocalUser) -> None:
    if account.is_admin and inspect(account).attrs.is_admin.history.has_changes():
        _note_account(connection, ADMIN_GRANTED, account)
