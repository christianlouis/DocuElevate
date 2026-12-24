"""OAuth sign-in for IMAP mailboxes (XOAUTH2): Microsoft (#1704) and Google (#1705).

Microsoft switched off password (Basic) authentication for IMAP on Outlook.com and Exchange Online, so those
mailboxes can only be read with an OAuth access token.  Gmail still takes app passwords, but signing in with Google
is what people expect.  This module holds everything that is not HTTP routing:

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
AUTH_GOOGLE = "oauth_google"
OAUTH_AUTH_TYPES = frozenset({AUTH_MICROSOFT, AUTH_GOOGLE})

MICROSOFT = "microsoft"
GOOGLE = "google"

MICROSOFT_IMAP_HOST = "outlook.office365.com"
MICROSOFT_IMAP_PORT = 993
# IMAP needs the Outlook resource; a token for Microsoft Graph is not accepted by the IMAP server.
MICROSOFT_SCOPES = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access openid email"

GOOGLE_IMAP_HOST = "imap.gmail.com"
GOOGLE_IMAP_PORT = 993
# IMAP needs the full Gmail scope, which Google classes as "restricted" (see docs/GoogleDriveSetup.md).
GOOGLE_SCOPES = "https://mail.google.com/ openid email"
GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # nosec B105 - endpoint URL, not a secret


@dataclass(frozen=True)
class MailProvider:
    """A mail provider whose IMAP server accepts XOAUTH2."""

    key: str
    auth_type: str
    label: str
    imap_host: str
    imap_port: int
    scopes: str


PROVIDERS: dict[str, MailProvider] = {
    MICROSOFT: MailProvider(
        MICROSOFT, AUTH_MICROSOFT, "Microsoft", MICROSOFT_IMAP_HOST, MICROSOFT_IMAP_PORT, MICROSOFT_SCOPES
    ),
    GOOGLE: MailProvider(GOOGLE, AUTH_GOOGLE, "Google", GOOGLE_IMAP_HOST, GOOGLE_IMAP_PORT, GOOGLE_SCOPES),
}
_BY_AUTH_TYPE = {p.auth_type: p for p in PROVIDERS.values()}


def provider_for(auth_type: str | None) -> MailProvider | None:
    """Return the provider of an OAuth ``auth_type``, or ``None`` for password accounts."""
    return _BY_AUTH_TYPE.get(auth_type or "")


def callback_path(provider: str = MICROSOFT) -> str:
    """Path of the OAuth callback route for *provider*."""
    return f"/api/imap-accounts/oauth/{provider}/callback"


CALLBACK_PATH = callback_path(MICROSOFT)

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


def google_client() -> tuple[str, str] | None:
    """Return ``(client_id, client_secret)`` of the Google OAuth client, or ``None``.

    The Google Drive OAuth client is reused: the operator adds the Gmail scope and the redirect URI to it.
    """
    client_id = (settings.google_drive_client_id or "").strip()
    client_secret = (settings.google_drive_client_secret or "").strip()
    if not client_id or not client_secret:
        return None
    return client_id, client_secret


def google_configured() -> bool:
    """Whether "Connect Gmail" can be offered."""
    return google_client() is not None


def configured(provider: str) -> bool:
    """Whether sign-in for *provider* can be offered."""
    if provider == MICROSOFT:
        return microsoft_configured()
    if provider == GOOGLE:
        return google_configured()
    return False


def redirect_uri(base_url: str, provider: str = MICROSOFT) -> str:
    """Absolute callback URL; ``PUBLIC_BASE_URL`` wins over the request's own base URL."""
    return (settings.public_base_url or base_url).rstrip("/") + callback_path(provider)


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


def google_authorize_url(*, client_id: str, redirect: str, state: str, login_hint: str = "") -> str:
    """Build the Google authorize URL with offline access, so a refresh token is issued."""
    url = (
        f"{GOOGLE_AUTHORIZE_URL}?client_id={quote(client_id, safe='')}&response_type=code"
        f"&redirect_uri={quote(redirect, safe='')}&scope={quote(GOOGLE_SCOPES, safe='')}"
        f"&state={quote(state, safe='')}&access_type=offline&include_granted_scopes=false"
        f"&prompt={quote('consent select_account', safe='')}"
    )
    if login_hint:
        url += f"&login_hint={quote(login_hint, safe='')}"
    return url


def authorize_url(provider: str, *, redirect: str, state: str, login_hint: str = "") -> str:
    """Build the authorize URL for *provider*; raise :class:`MailOAuthError` when it is not configured."""
    if provider == MICROSOFT:
        ms = microsoft_client()
        if ms is None:
            raise MailOAuthError("Microsoft sign-in is not configured.")
        return microsoft_authorize_url(
            client_id=ms[0], tenant=ms[2], redirect=redirect, state=state, login_hint=login_hint
        )
    if provider == GOOGLE:
        google = google_client()
        if google is None:
            raise MailOAuthError("Google sign-in is not configured.")
        return google_authorize_url(client_id=google[0], redirect=redirect, state=state, login_hint=login_hint)
    raise MailOAuthError("Unknown mail provider.")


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


def _token_request(tenant: str, payload: dict[str, str], provider: str = MICROSOFT) -> dict[str, Any]:
    """POST to the provider's token endpoint; raise :class:`MailOAuthError` with a safe message on failure."""
    label = PROVIDERS[provider].label
    if provider == GOOGLE:
        url = GOOGLE_TOKEN_URL
    else:
        url = f"https://login.microsoftonline.com/{quote(tenant, safe='')}/oauth2/v2.0/token"
    try:
        response = requests.post(url, data=payload, timeout=settings.http_request_timeout)
    except requests.exceptions.RequestException as exc:
        logger.warning("%s token endpoint unreachable: %s", label, type(exc).__name__)
        raise MailOAuthError(f"{label} sign-in service is not reachable. DocuElevate will try again.") from exc
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
        code = str(data.get("error") or "provider_error") if isinstance(data, dict) else "provider_error"
        # Only the OAuth error code is logged, never the response body (it can echo tokens or user data).
        logger.warning("%s token request failed: status=%s error=%s", label, response.status_code, code[:64])
        if code in {"invalid_grant", "interaction_required", "consent_required"}:
            raise MailOAuthError(expired_message(provider))
        raise MailOAuthError(f"{label} sign-in failed. Sign in to the mailbox again.")
    return data


def expired_message(provider: str) -> str:
    """The fixed, user-safe message for a sign-in that has to be repeated."""
    label = PROVIDERS[provider].label if provider in PROVIDERS else "Mailbox"
    return f"{label} sign-in has expired. Sign in to the mailbox again."


def sign_in_expired(account: Any) -> bool:
    """Return True when the provider ended the sign-in, so the mailbox rests until the person signs in again."""
    provider = provider_for(getattr(account, "auth_type", None))
    return provider is not None and account.last_error == expired_message(provider.key)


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


def exchange_google_code(*, code: str, redirect: str) -> dict[str, Any]:
    """Exchange a Google authorization code; return tokens, expiry and the signed-in Gmail address."""
    client = google_client()
    if client is None:
        raise MailOAuthError("Google sign-in is not configured.")
    client_id, client_secret = client
    data = _token_request(
        "",
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
        },
        GOOGLE,
    )
    if not data.get("refresh_token"):
        raise MailOAuthError("Google did not allow offline access. Sign in again and accept all permissions.")
    granted = set(str(data.get("scope") or GOOGLE_SCOPES).split())
    if "https://mail.google.com/" not in granted:
        raise MailOAuthError("Google did not grant mail access. Sign in again and allow access to Gmail.")
    claims = _jwt_claims(str(data.get("id_token") or ""))
    email = str(claims.get("email") or "").strip() if claims.get("email_verified", True) else ""
    return {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expires_at": _expires_at(data),
        "email": email,
    }


def exchange_code(provider: str, *, code: str, redirect: str) -> dict[str, Any]:
    """Exchange an authorization code with *provider*."""
    if provider == MICROSOFT:
        return exchange_microsoft_code(code=code, redirect=redirect)
    if provider == GOOGLE:
        return exchange_google_code(code=code, redirect=redirect)
    raise MailOAuthError("Unknown mail provider.")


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
    provider = provider_for(account.auth_type)
    if provider is None:
        raise MailOAuthError("This mailbox does not use sign-in.")
    expires_at = _aware(account.oauth_token_expires_at)
    cached = decrypt_value(account.oauth_access_token) if account.oauth_access_token else None
    if cached and expires_at and expires_at - _EXPIRY_MARGIN > datetime.now(timezone.utc):
        return XOAuth2Credential(cached)

    refresh_token = decrypt_value(account.oauth_refresh_token) if account.oauth_refresh_token else None
    if not refresh_token:
        raise MailOAuthError(expired_message(provider.key))
    data = _refresh(provider.key, refresh_token)
    store_tokens(
        account,
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),
        expires_at=_expires_at(data),
    )
    if db is not None:
        db.commit()
    return XOAuth2Credential(data["access_token"])


def _refresh(provider: str, refresh_token: str) -> dict[str, Any]:
    """Trade a refresh token for a new access token at *provider*."""
    if provider == GOOGLE:
        google = google_client()
        if google is None:
            raise MailOAuthError("Google sign-in is not configured.")
        return _token_request(
            "",
            {
                "client_id": google[0],
                "client_secret": google[1],
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            GOOGLE,
        )
    ms = microsoft_client()
    if ms is None:
        raise MailOAuthError("Microsoft sign-in is not configured.")
    client_id, client_secret, tenant = ms
    return _token_request(
        tenant,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": MICROSOFT_SCOPES,
        },
    )


def revoke_google(refresh_token: str | None) -> bool:
    """Ask Google to end the access this token stands for. Never raises: the stored token is deleted either way."""
    token = decrypt_value(refresh_token) if refresh_token else None
    if not token:
        return False
    try:
        response = requests.post(GOOGLE_REVOKE_URL, data={"token": token}, timeout=settings.http_request_timeout)
    except requests.exceptions.RequestException as exc:
        logger.warning("Google could not be told to end mailbox access: %s", type(exc).__name__)
        return False
    if response.status_code != 200:
        logger.warning("Google did not confirm the end of mailbox access: status=%s", response.status_code)
        return False
    return True


def account_secret(account: Any, db: Any | None = None) -> str | XOAuth2Credential | None:
    """Return what :func:`imap_login` needs for a ``UserImapAccount``: its password or an access token."""
    if getattr(account, "auth_type", AUTH_PASSWORD) in OAUTH_AUTH_TYPES:
        return access_credential(account, db)
    return decrypt_value(account.password) if account.password else None
