"""Passkeys (WebAuthn) for local accounts (#1710).

A passkey replaces password and second factor at once: the device holds the private key and checks the person with
fingerprint, face or PIN. It is bound to the address of this server, so it needs a host name and HTTPS (or localhost).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import webauthn
from fastapi import Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.config import settings
from app.models import LocalUser, LocalUserPasskey
from app.services import login_tickets
from app.utils.branding import instance_brand

logger = logging.getLogger(__name__)

MAX_PASSKEYS = 20
#: Longest answer of a browser that is looked at.
MAX_ANSWER = 20_000


@dataclass(frozen=True)
class Site:
    """The address passkeys are bound to."""

    rp_id: str
    origin: str


def site(request: Request) -> Site | None:
    """Return the address for passkeys, or ``None`` when browsers refuse them here.

    It comes from the settings and never from the ``Host`` header, except for localhost during development.
    """
    if request.url.hostname == "localhost":
        return Site("localhost", f"{request.url.scheme}://{request.url.netloc}")
    parts = urlsplit((settings.public_base_url or f"https://{settings.external_hostname}").strip())
    host = parts.hostname or ""
    if parts.scheme != "https" or "." not in host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return Site(host, f"{parts.scheme}://{parts.netloc}")
    return None


def available(request: Request) -> bool:
    """Return whether people can sign in with a passkey here."""
    return bool(settings.auth_enabled and settings.multi_user_enabled and site(request))


def _hash(credential_id: bytes) -> str:
    return hashlib.sha256(credential_id).hexdigest()


def of_user(db: Session, local_user_id: int) -> list[LocalUserPasskey]:
    """Return the passkeys of an account, oldest first."""
    return (
        db.query(LocalUserPasskey)
        .filter(LocalUserPasskey.local_user_id == local_user_id)
        .order_by(LocalUserPasskey.id)
        .all()
    )


def start_registration(db: Session, here: Site, user: LocalUser) -> tuple[str, dict[str, Any]]:
    """Return the ticket and the options with which the browser creates a passkey."""
    existing = of_user(db, int(user.id))
    handle = str(existing[0].user_handle) if existing else bytes_to_base64url(secrets.token_bytes(32))
    options = webauthn.generate_registration_options(
        rp_id=here.rp_id,
        rp_name=instance_brand(db).name,
        user_name=str(user.email),
        user_display_name=str(user.display_name or user.username),
        user_id=base64url_to_bytes(handle),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(str(one.credential_id))) for one in existing
        ],
    )
    payload = {"challenge": bytes_to_base64url(options.challenge), "handle": handle}
    ticket = login_tickets.issue(db, login_tickets.PASSKEY_NEW, int(user.id), payload)
    return ticket, json.loads(webauthn.options_to_json(options))


def finish_registration(
    db: Session, here: Site, user: LocalUser, ticket: object, credential: dict[str, Any], name: str
) -> LocalUserPasskey | None:
    """Check the browser's answer and store the public key; ``None`` when something does not fit."""
    started = login_tickets.claim(db, ticket, login_tickets.PASSKEY_NEW, int(user.id))
    if started is None:
        return None
    try:
        verified = webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(started["challenge"]),
            expected_rp_id=here.rp_id,
            expected_origin=here.origin,
            require_user_verification=True,
        )
    except Exception as exc:  # the answer is untrusted input: whatever goes wrong in reading it means "no"
        logger.warning("[SECURITY] PASSKEY_REGISTRATION_REFUSED reason=%s", type(exc).__name__)
        return None
    passkey = LocalUserPasskey(
        local_user_id=user.id,
        credential_hash=_hash(verified.credential_id),
        credential_id=bytes_to_base64url(verified.credential_id),
        public_key=bytes_to_base64url(verified.credential_public_key),
        user_handle=started["handle"],
        sign_count=verified.sign_count,
        name=name,
    )
    db.add(passkey)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    db.refresh(passkey)
    return passkey


def start_login(db: Session, here: Site) -> tuple[str, dict[str, Any]]:
    """Return the ticket and the options for a sign-in. They are the same for everybody and name no account."""
    options = webauthn.generate_authentication_options(
        rp_id=here.rp_id, user_verification=UserVerificationRequirement.REQUIRED
    )
    payload = {"challenge": bytes_to_base64url(options.challenge)}
    return login_tickets.issue(db, login_tickets.PASSKEY_LOGIN, None, payload), json.loads(
        webauthn.options_to_json(options)
    )


def finish_login(db: Session, here: Site, ticket: object, answer: str) -> LocalUser | None:
    """Return the account whose passkey signed the challenge, or ``None``."""
    started = login_tickets.claim(db, ticket, login_tickets.PASSKEY_LOGIN)
    if started is None or len(answer) > MAX_ANSWER:
        return None
    try:
        credential = json.loads(answer)
        credential_hash = _hash(base64url_to_bytes(credential["rawId"]))
        passkey = db.query(LocalUserPasskey).filter(LocalUserPasskey.credential_hash == credential_hash).first()
        handle = str(credential["response"].get("userHandle") or "")
        if passkey is None or not secrets.compare_digest(
            handle.rstrip("=").encode(), str(passkey.user_handle).encode()
        ):
            logger.warning("[SECURITY] PASSKEY_LOGIN_REFUSED reason=unknown_passkey")
            return None
        verified = webauthn.verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(started["challenge"]),
            expected_rp_id=here.rp_id,
            expected_origin=here.origin,
            credential_public_key=base64url_to_bytes(str(passkey.public_key)),
            credential_current_sign_count=int(passkey.sign_count),
            require_user_verification=True,
        )
    except Exception as exc:  # the answer is untrusted input: whatever goes wrong in reading it means "no"
        logger.warning("[SECURITY] PASSKEY_LOGIN_REFUSED reason=%s", type(exc).__name__)
        return None
    db.query(LocalUserPasskey).filter(LocalUserPasskey.id == passkey.id).update(
        {
            LocalUserPasskey.sign_count: verified.new_sign_count,
            LocalUserPasskey.last_used_at: datetime.now(timezone.utc),
        },
        synchronize_session=False,
    )
    db.commit()
    return db.query(LocalUser).filter(LocalUser.id == passkey.local_user_id).first()
