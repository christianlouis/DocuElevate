"""OAuth sign-in for IMAP mailboxes (XOAUTH2), starting with Microsoft (#1704).

Microsoft switched off password (Basic) authentication for IMAP on Outlook.com and Exchange Online, so those
mailboxes can only be read with an OAuth access token.  This module holds everything that is not HTTP routing:

* the one-time OAuth transaction (state) kept encrypted in Redis, as for the OneDrive wizard,
* the authorize URL, the code exchange and the token refresh,
* :class:`XOAuth2Credential`, which travels through the IMAP poller in place of a password, and
* :func:`imap_login`, the single place that signs an ``imaplib`` connection in with either kind of secret.

Tokens are stored encrypted (``app.utils.encryption``) and never logged.
"""

from __future__ import annotations

import base64
import hashlib
import imaplib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import redis
import requests

from app.config import settings
from app.utils.encryption import decrypt_value, encrypt_value

logger = logging.getLogger(__name__)

AUTH_PASSWORD = "password"
AUTH_MICROSOFT = "oauth_microsoft"
OAUTH_AUTH_TYPES = frozenset({AUTH_MICROSOFT})

MICROSOFT_IMAP_HOST = "outlook.office365.com"
MICROSOFT_IMAP_PORT = 993
# IMAP needs the Outlook resource; a token for Microsoft Graph is not accepted by the IMAP server.
MICROSOFT_SCOPES = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access openid email"
CALLBACK_PATH = "/api/imap-accounts/oauth/microsoft/callback"

_KEY_PREFIX = "docuelevate:mail-oauth:"
_TTL_SECONDS = 600
# Refresh a little before the provider's expiry so a slow poll does not start with a token that dies mid-way.
_EXPIRY_MARGIN = timedelta(minutes=5)
_CONSUME_SCRIPT = """
local value = redis.call('GET', KEYS[1])
if value then redis.call('DEL', KEYS[1]) end
return value
"""


class MailOAuthError(RuntimeError):
    """A token could not be obtained.  The message is safe to show and to store in ``last_error``."""


class MailOAuthTransactionUnavailable(RuntimeError):
    """Raised when the one-time OAuth transaction cannot be stored or read safely."""


@dataclass(frozen=True)
class XOAuth2Credential:
    """An OAuth access token used in place of an IMAP password.

    ``str()`` and ``repr()`` never contain the token, so the object can pass through code that hashes or logs the
    "password" (for example the connection-cache fingerprint) without leaking it.
    """

    access_token: str = field(repr=False)

    def __str__(self) -> str:
        return "xoauth2:" + hashlib.sha256(self.access_token.encode()).hexdigest()


def imap_login(mail: imaplib.IMAP4, username: str, secret: str | XOAuth2Credential) -> None:
    """Sign *mail* in with a password (IMAP LOGIN) or an OAuth token (SASL XOAUTH2)."""
    if isinstance(secret, XOAuth2Credential):
        payload = f"user={username}\x01auth=Bearer {secret.access_token}\x01\x01".encode()
        mail.authenticate("XOAUTH2", lambda _challenge: payload)
        return
    mail.login(username, secret)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def microsoft_client() -> tuple[str, str, str] | None:
    """Return ``(client_id, client_secret, tenant)`` of the Microsoft app registration, or ``None``.

    The OneDrive app registration is reused: the operator only has to add the IMAP permission and the redirect URI.
    """
    client_id = (settings.onedrive_client_id or "").strip()
    client_secret = (settings.onedrive_client_secret or "").strip()
    tenant = (settings.onedrive_tenant_id or "common").strip() or "common"
    if not client_id or not client_secret:
        return None
    return client_id, client_secret, tenant


def microsoft_configured() -> bool:
    """Whether "Connect Microsoft mailbox" can be offered."""
    return microsoft_client() is not None


def redirect_uri(base_url: str) -> str:
    """Absolute callback URL; ``PUBLIC_BASE_URL`` wins over the request's own base URL."""
    return (settings.public_base_url or base_url).rstrip("/") + CALLBACK_PATH


def microsoft_authorize_url(*, client_id: str, tenant: str, redirect: str, state: str, login_hint: str = "") -> str:
    """Build the Microsoft identity platform authorize URL."""
    url = (
        f"https://login.microsoftonline.com/{quote(tenant, safe='')}/oauth2/v2.0/authorize"
        f"?client_id={quote(client_id, safe='')}&response_type=code&response_mode=query"
        f"&redirect_uri={quote(redirect, safe='')}&scope={quote(MICROSOFT_SCOPES, safe='')}"
        f"&state={quote(state, safe='')}&prompt=select_account"
    )
    if login_hint:
        url += f"&login_hint={quote(login_hint, safe='')}"
    return url


# ---------------------------------------------------------------------------
# One-time transaction (state)
# ---------------------------------------------------------------------------


def _redis() -> redis.Redis:
    try:
        client = redis.Redis.from_url(
            settings.redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
        )
        client.ping()
        return client
    except Exception as exc:  # noqa: BLE001
        raise MailOAuthTransactionUnavailable("Mail sign-in is unavailable right now") from exc


def store_transaction(state: str, transaction: dict[str, Any]) -> None:
    """Encrypt and store a transaction for ten minutes; a state can be stored once."""
    encrypted = encrypt_value(json.dumps(transaction))
    if not encrypted or not encrypted.startswith("enc:"):
        raise MailOAuthTransactionUnavailable("Mail sign-in needs encryption to be configured")
    try:
        stored = _redis().set(f"{_KEY_PREFIX}{state}", encrypted, ex=_TTL_SECONDS, nx=True)
    except MailOAuthTransactionUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MailOAuthTransactionUnavailable("Mail sign-in is unavailable right now") from exc
    if not stored:
        raise MailOAuthTransactionUnavailable("Could not start mail sign-in")


def consume_transaction(state: str) -> dict[str, Any] | None:
    """Return and delete the transaction in one step, so a state works only once."""
    try:
        encrypted = _redis().eval(_CONSUME_SCRIPT, 1, f"{_KEY_PREFIX}{state}")
    except MailOAuthTransactionUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MailOAuthTransactionUnavailable("Mail sign-in is unavailable right now") from exc
    if not encrypted:
        return None
    try:
        transaction = json.loads(decrypt_value(encrypted) or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        logger.warning("Discarding an unreadable mail OAuth transaction")
        return None
    return transaction if isinstance(transaction, dict) else None


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def _token_request(tenant: str, payload: dict[str, str]) -> dict[str, Any]:
    """POST to the Microsoft token endpoint; raise :class:`MailOAuthError` with a safe message on failure."""
    url = f"https://login.microsoftonline.com/{quote(tenant, safe='')}/oauth2/v2.0/token"
    try:
        response = requests.post(url, data=payload, timeout=settings.http_request_timeout)
    except requests.exceptions.RequestException as exc:
        logger.warning("Microsoft token endpoint unreachable: %s", type(exc).__name__)
        raise MailOAuthError("Microsoft sign-in service is not reachable. DocuElevate will try again.") from exc
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
        code = str(data.get("error") or "provider_error") if isinstance(data, dict) else "provider_error"
        # Only the OAuth error code is logged, never the response body (it can echo tokens or user data).
        logger.warning("Microsoft token request failed: status=%s error=%s", response.status_code, code[:64])
        if code in {"invalid_grant", "interaction_required", "consent_required"}:
            raise MailOAuthError("Microsoft sign-in has expired. Sign in to the mailbox again.")
        raise MailOAuthError("Microsoft sign-in failed. Sign in to the mailbox again.")
    return data


def _jwt_claims(token: str) -> dict[str, Any]:
    """Read the claims of an ID token received directly from the token endpoint over TLS.

    The signature is not checked: the token comes from our own back-channel request, not from the browser, and the
    claims are only used to prefill the mailbox address.
    """
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(part.encode()))
    except (IndexError, ValueError, json.JSONDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def exchange_microsoft_code(*, code: str, redirect: str) -> dict[str, Any]:
    """Exchange an authorization code; return tokens, expiry and the signed-in mailbox address."""
    client = microsoft_client()
    if client is None:
        raise MailOAuthError("Microsoft sign-in is not configured.")
    client_id, client_secret, tenant = client
    data = _token_request(
        tenant,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "scope": MICROSOFT_SCOPES,
        },
    )
    if not data.get("refresh_token"):
        raise MailOAuthError("Microsoft did not allow offline access. Sign in again and accept all permissions.")
    claims = _jwt_claims(str(data.get("id_token") or ""))
    email = str(claims.get("email") or claims.get("preferred_username") or "").strip()
    return {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expires_at": _expires_at(data),
        "email": email,
    }


def _expires_at(data: dict[str, Any]) -> datetime:
    try:
        seconds = int(data.get("expires_in") or 3600)
    except (TypeError, ValueError):
        seconds = 3600
    return datetime.now(timezone.utc) + timedelta(seconds=max(seconds, 60))


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def store_tokens(account: Any, *, access_token: str, refresh_token: str | None, expires_at: datetime) -> None:
    """Write encrypted tokens onto a ``UserImapAccount``; the caller commits."""
    account.oauth_access_token = encrypt_value(access_token)
    if refresh_token:
        account.oauth_refresh_token = encrypt_value(refresh_token)
    account.oauth_token_expires_at = expires_at


def access_credential(account: Any, db: Any | None = None) -> XOAuth2Credential:
    """Return a valid access token for an OAuth ``UserImapAccount``, refreshing it when needed.

    A refreshed token (and a rotated refresh token) is stored on the account and committed when *db* is given.
    Raises :class:`MailOAuthError` when the account has to be signed in again.
    """
    if account.auth_type != AUTH_MICROSOFT:
        raise MailOAuthError("This mailbox does not use sign-in.")
    expires_at = _aware(account.oauth_token_expires_at)
    cached = decrypt_value(account.oauth_access_token) if account.oauth_access_token else None
    if cached and expires_at and expires_at - _EXPIRY_MARGIN > datetime.now(timezone.utc):
        return XOAuth2Credential(cached)

    refresh_token = decrypt_value(account.oauth_refresh_token) if account.oauth_refresh_token else None
    if not refresh_token:
        raise MailOAuthError("Microsoft sign-in has expired. Sign in to the mailbox again.")
    client = microsoft_client()
    if client is None:
        raise MailOAuthError("Microsoft sign-in is not configured.")
    client_id, client_secret, tenant = client
    data = _token_request(
        tenant,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": MICROSOFT_SCOPES,
        },
    )
    store_tokens(
        account,
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),
        expires_at=_expires_at(data),
    )
    if db is not None:
        db.commit()
    return XOAuth2Credential(data["access_token"])


def account_secret(account: Any, db: Any | None = None) -> str | XOAuth2Credential | None:
    """Return what :func:`imap_login` needs for a ``UserImapAccount``: its password or an access token."""
    if getattr(account, "auth_type", AUTH_PASSWORD) in OAUTH_AUTH_TYPES:
        return access_credential(account, db)
    return decrypt_value(account.password) if account.password else None
