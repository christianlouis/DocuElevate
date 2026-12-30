"""OAuth 2.1 authorization server for the remote MCP endpoint (#1560).

The MCP SDK implements the protocol (metadata, PKCE, registration, token and revocation endpoints); this module
stores clients and grants and issues the tokens.  A token works for ``/mcp`` only, never for the REST API, and it
only ever allows reading.

Flow: ``/authorize`` checks the client and sends the browser to ``/oauth/consent`` with the signed request.  There
the signed-in user decides, :func:`create_grant` stores the decision with a one-time code, and the assistant
exchanges the code for tokens at ``/token``.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit

from itsdangerous import BadSignature, URLSafeTimedSerializer
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import database
from app.config import settings
from app.models import McpOAuthClient, McpOAuthGrant
from app.utils.encryption import decrypt_value, encrypt_value

logger = logging.getLogger(__name__)

SCOPE_READ = "read"
SCOPE_FULLTEXT = "read_fulltext"
#: Contents of especially sensitive documents (level D2) and of documents not classified yet (#1577).
SCOPE_SENSITIVE = "read_sensitive"
SCOPE_TAX = "tax:read"
SCOPE_TAX_WRITE = "tax:write"
SCOPE_QUESTIONS = "questions:write"
SCOPE_TASKS = "tasks:write"
SCOPE_PROFILE_READ = "profile:read"
SCOPE_PROFILE_WRITE = "profile:write"
#: Date, amount and payee of business payments that lack a receipt (#1805).
SCOPE_PAYMENTS = "payments:read"
#: Write letters as drafts and ask the user to send them.
SCOPE_LETTERS = "letters:write"
#: Send letters by post without asking the user first. Costs money.
SCOPE_LETTERS_SEND = "letters:send"
#: Internal, never granted or advertised: see ``McpOAuthGrant.reads_unclassified``.
SCOPE_UNCLASSIFIED = "internal:read_unclassified"
#: Everything an assistant can ask for. There is no scope that changes anything.
#: What the consent page offers besides reading, one check box each (#1563). None of it is on by itself.
EXTRAS = {
    "ask": (SCOPE_QUESTIONS, SCOPE_TAX_WRITE),
    "tasks": (SCOPE_TASKS,),
    "profile": (SCOPE_PROFILE_READ, SCOPE_PROFILE_WRITE),
    "payments": (SCOPE_PAYMENTS,),
    "letters": (SCOPE_LETTERS,),
    "letters_send": (SCOPE_LETTERS_SEND,),
}
SUPPORTED_SCOPES = (
    SCOPE_READ,
    SCOPE_FULLTEXT,
    SCOPE_SENSITIVE,
    SCOPE_TAX,
    *(scope for scopes in EXTRAS.values() for scope in scopes),
)
#: Hosts whose names people know. Every other host gets a warning on the consent page.
KNOWN_HOSTS = {"claude.ai": "Claude", "claude.com": "Claude", "chatgpt.com": "ChatGPT"}

CONSENT_PATH = "/oauth/consent"
#: How long the consent page may stay open (includes signing in).
CONSENT_MAX_AGE = 30 * 60
CODE_LIFETIME = timedelta(minutes=5)
ACCESS_LIFETIME = timedelta(hours=1)
#: A connection that is not used for this long has to be allowed again ...
REFRESH_LIFETIME = timedelta(days=90)
#: ... and every connection at the latest after this time (same limit as scoped API tokens).
GRANT_LIFETIME = timedelta(days=365)
#: A refresh token may be presented again for this long, in case the answer to the first try got lost.
ROTATION_GRACE = timedelta(seconds=60)
#: Registrations nobody ever allowed are removed after this time.
UNUSED_CLIENT_LIFETIME = timedelta(days=30)
MAX_REDIRECT_URIS = 10

_LOOPBACK = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    """SQLite returns naive datetimes; they are UTC."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _timestamp(value: datetime) -> int:
    return int(_aware(value).timestamp())


def _hash(value: str) -> str:
    from app.api.api_tokens import hash_token

    return hash_token(value)


def is_loopback(uri: str) -> bool:
    """Return whether a redirect address points at the user's own computer."""
    return (urlsplit(uri).hostname or "") in _LOOPBACK


def redirect_uri_allowed(uri: str) -> bool:
    """Accept HTTPS addresses, and plain HTTP only for apps on the user's own computer."""
    parts = urlsplit(uri)
    if not parts.hostname or parts.username or parts.password or parts.fragment:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and is_loopback(uri))


class McpClient(OAuthClientInformationFull):
    """A registered client with two relaxations real assistants need."""

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        """Drop scopes DocuElevate does not have (e.g. ``offline_access``) instead of refusing the request."""
        requested = [scope for scope in (requested_scope or "").split() if scope in SUPPORTED_SCOPES]
        return requested or None

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        """Ignore the port of loopback addresses (RFC 8252, section 7.3); native apps pick a new one every time."""
        if redirect_uri is not None and is_loopback(str(redirect_uri)):
            wanted = urlsplit(str(redirect_uri))
            for registered in self.redirect_uris or []:
                known = urlsplit(str(registered))
                if (known.scheme, known.hostname, known.path, known.query) == (
                    wanted.scheme,
                    wanted.hostname,
                    wanted.path,
                    wanted.query,
                ):
                    return redirect_uri
        return super().validate_redirect_uri(redirect_uri)


# ---------------------------------------------------------------------------
# Consent page
# ---------------------------------------------------------------------------


def _serializer() -> URLSafeTimedSerializer:
    if not settings.session_secret:
        raise RuntimeError("SESSION_SECRET is required for the remote MCP server")
    return URLSafeTimedSerializer(settings.session_secret, salt="mcp-oauth-consent")


def read_consent_request(value: str) -> dict[str, Any] | None:
    """Return the authorization request behind a consent link, or ``None`` when it is forged or too old."""
    try:
        data = _serializer().loads(value, max_age=CONSENT_MAX_AGE)
    except BadSignature:
        return None
    return data if isinstance(data, dict) else None


def redirect_with(uri: str, **params: str | None) -> str:
    """Append query parameters to a redirect address."""
    query = urlencode({key: value for key, value in params.items() if value is not None})
    return f"{uri}{'&' if urlsplit(uri).query else '?'}{query}"


def create_grant(
    db: Session,
    owner_id: str,
    consent: dict[str, Any],
    *,
    full_text: bool,
    sensitive: bool = False,
    extras: Collection[str] = (),
) -> str:
    """Store the user's permission and return the address that hands the one-time code to the assistant.

    *sensitive* also releases the contents of level D2 and of documents without a level; it needs *full_text*.
    *extras* are the keys of :data:`EXTRAS` the user ticked.
    """
    withheld = (
        set() if full_text and sensitive else {SCOPE_SENSITIVE} if full_text else {SCOPE_FULLTEXT, SCOPE_SENSITIVE}
    )
    withheld |= {scope for key, scopes in EXTRAS.items() if key not in extras for scope in scopes}
    requested = set(consent.get("scopes") or SUPPORTED_SCOPES)
    scopes = [
        scope for scope in SUPPORTED_SCOPES if scope == SCOPE_READ or (scope in requested and scope not in withheld)
    ]
    code = secrets.token_urlsafe(32)
    now = _now()
    grant = McpOAuthGrant(
        owner_id=owner_id,
        client_id=consent["client_id"],
        client_name=consent.get("client_name"),
        redirect_host=(urlsplit(consent["redirect_uri"]).hostname or "")[:255],
        scopes=json.dumps(scopes),
        resource=consent["resource"],
        code_hash=_hash(code),
        code_params=json.dumps({key: consent[key] for key in ("redirect_uri", "explicit", "code_challenge")}),
        code_expires_at=now + CODE_LIFETIME,
        created_at=now,
        expires_at=now + GRANT_LIFETIME,
    )
    db.add(grant)
    db.commit()
    logger.info("MCP access allowed: grant=%s", grant.id)
    return redirect_with(consent["redirect_uri"], code=code, state=consent.get("state"))


def assistant_name(grant: McpOAuthGrant) -> str:
    """The name to show for a connection. A known host decides it; what an app calls itself proves nothing."""
    return KNOWN_HOSTS.get(str(grant.redirect_host)) or str(grant.client_name or grant.redirect_host)


def extras_of(scopes: Collection[str]) -> list[str]:
    """Return the keys of :data:`EXTRAS` that *scopes* contain."""
    return [key for key, wanted in EXTRAS.items() if set(wanted) & set(scopes)]


def active_grants(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """Return the user's connected assistants, newest first."""
    rows = (
        db.query(McpOAuthGrant)
        .filter(
            McpOAuthGrant.owner_id == owner_id,
            McpOAuthGrant.revoked_at.is_(None),
            McpOAuthGrant.refresh_hash.isnot(None),
        )
        .order_by(McpOAuthGrant.id.desc())
        .all()
    )
    now = _now()
    return [
        {
            "id": row.id,
            "name": row.client_name or row.redirect_host,
            "host": row.redirect_host,
            "full_text": SCOPE_FULLTEXT in json.loads(row.scopes),
            "sensitive": SCOPE_SENSITIVE in json.loads(row.scopes),
            "extras": extras_of(json.loads(row.scopes)),
            "created_at": row.created_at,
            "last_used_at": row.last_used_at,
        }
        for row in rows
        if _aware(row.refresh_expires_at) > now
    ]


def revoke_grant(db: Session, owner_id: str, grant_id: int) -> bool:
    """End one of the user's connections; returns ``False`` when it is not theirs."""
    changed = (
        db.query(McpOAuthGrant)
        .filter(McpOAuthGrant.id == grant_id, McpOAuthGrant.owner_id == owner_id, McpOAuthGrant.revoked_at.is_(None))
        .update({"revoked_at": _now()}, synchronize_session=False)
    )
    db.commit()
    if changed:
        logger.info("MCP access revoked: grant=%s", grant_id)
    return bool(changed)


# ---------------------------------------------------------------------------
# Provider for the MCP SDK
# ---------------------------------------------------------------------------


class McpOAuthProvider:
    """Database-backed ``OAuthAuthorizationServerProvider``; the public methods are the SDK's interface."""

    def __init__(self, base_url: str, resource: str) -> None:
        self.base_url = base_url
        self.resource = resource

    @staticmethod
    async def _db(func: Any, *args: Any) -> Any:
        def call() -> Any:
            with database.SessionLocal() as db:
                return func(db, *args)

        return await run_in_threadpool(call)

    # -- clients ------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """Return a registered client."""

        def load(db: Session) -> McpClient | None:
            row = db.get(McpOAuthClient, client_id)
            if row is None:
                return None
            data = json.loads(row.metadata_json)
            data["client_secret"] = decrypt_value(row.client_secret) if row.client_secret else None
            return McpClient.model_validate(data)

        return await self._db(load)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Store a client that registered itself."""
        uris = [str(uri) for uri in client_info.redirect_uris or []]
        if not uris or len(uris) > MAX_REDIRECT_URIS or not all(redirect_uri_allowed(uri) for uri in uris):
            raise RegistrationError("invalid_redirect_uri", "Redirect URIs must use HTTPS or a loopback address")
        name = " ".join((client_info.client_name or "").split())[:100] or None

        def store(db: Session) -> None:
            used = db.query(McpOAuthGrant.client_id)
            db.query(McpOAuthClient).filter(
                McpOAuthClient.created_at < _now() - UNUSED_CLIENT_LIFETIME, McpOAuthClient.client_id.not_in(used)
            ).delete(synchronize_session=False)
            secret = client_info.client_secret
            db.add(
                McpOAuthClient(
                    client_id=client_info.client_id,
                    client_name=name,
                    metadata_json=client_info.model_dump_json(exclude={"client_secret"}, exclude_none=True),
                    client_secret=encrypt_value(secret) if secret else None,
                )
            )
            db.commit()

        await self._db(store)

    # -- authorization ------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Send the browser to the consent page with the signed request."""
        if params.resource and params.resource.rstrip("/") != self.resource:
            raise AuthorizeError("invalid_target", f"This server only issues tokens for {self.resource}")
        name = " ".join((client.client_name or "").split())[:100] or None
        value = _serializer().dumps(
            {
                "client_id": client.client_id,
                "client_name": name,
                "redirect_uri": str(params.redirect_uri),
                "explicit": params.redirect_uri_provided_explicitly,
                "state": params.state,
                "scopes": params.scopes,
                "code_challenge": params.code_challenge,
                "resource": self.resource,
            }
        )
        return f"{self.base_url}{CONSENT_PATH}?{urlencode({'request': value})}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        """Return an unused code. A code that comes back a second time ends the connection it created."""

        def load(db: Session) -> AuthorizationCode | None:
            row = db.query(McpOAuthGrant).filter_by(code_hash=_hash(authorization_code)).first()
            if row is None or row.client_id != client.client_id or row.revoked_at is not None:
                return None
            if row.code_used_at is not None:
                self._revoke_reused(db, row, "authorization code")
                return None
            stored = json.loads(row.code_params)
            return AuthorizationCode(
                code=authorization_code,
                scopes=json.loads(row.scopes),
                expires_at=_timestamp(row.code_expires_at),
                client_id=row.client_id,
                code_challenge=stored["code_challenge"],
                redirect_uri=AnyUrl(stored["redirect_uri"]),
                redirect_uri_provided_explicitly=stored["explicit"],
                resource=row.resource,
                subject=row.owner_id,
            )

        return await self._db(load)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """Turn a code into the first pair of tokens (once)."""

        def exchange(db: Session) -> OAuthToken:
            now = _now()
            grant = db.query(McpOAuthGrant).filter(
                McpOAuthGrant.code_hash == _hash(authorization_code.code),
                McpOAuthGrant.client_id == client.client_id,
                McpOAuthGrant.code_used_at.is_(None),
                McpOAuthGrant.revoked_at.is_(None),
            )
            return self._issue(db, grant, authorization_code.scopes, {"code_used_at": now}, now)

        return await self._db(exchange)

    # -- tokens -------------------------------------------------------------

    @staticmethod
    def _revoke_reused(db: Session, row: McpOAuthGrant, what: str) -> None:
        logger.warning("[SECURITY] MCP %s used twice, connection ended: grant=%s", what, row.id)
        row.revoked_at = _now()
        db.commit()

    @staticmethod
    def _issue(db: Session, grant: Any, scopes: list[str], changes: dict[str, Any], now: datetime) -> OAuthToken:
        """Write new token hashes with one conditional UPDATE, so that two parallel requests cannot both win."""
        access, refresh = "dm_" + secrets.token_urlsafe(32), "dr_" + secrets.token_urlsafe(32)
        changed = grant.update(
            {
                "access_hash": _hash(access),
                "access_expires_at": now + ACCESS_LIFETIME,
                "refresh_hash": _hash(refresh),
                "refresh_expires_at": now + REFRESH_LIFETIME,
                **changes,
            },
            synchronize_session=False,
        )
        db.commit()
        if changed != 1:
            raise TokenError("invalid_grant", "The grant is no longer valid")
        return OAuthToken(
            access_token=access,
            expires_in=int(ACCESS_LIFETIME.total_seconds()),
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        """Return the current refresh token. An outdated one ends the connection (token theft, OAuth 2.1)."""

        def load(db: Session) -> RefreshToken | None:
            token_hash = _hash(refresh_token)
            row = (
                db.query(McpOAuthGrant)
                .filter(
                    (McpOAuthGrant.refresh_hash == token_hash) | (McpOAuthGrant.previous_refresh_hash == token_hash)
                )
                .first()
            )
            if row is None or row.client_id != client.client_id or row.revoked_at is not None:
                return None
            if row.refresh_hash != token_hash and _aware(row.rotated_at) + ROTATION_GRACE < _now():
                self._revoke_reused(db, row, "refresh token")
                return None
            return RefreshToken(
                token=refresh_token,
                client_id=row.client_id,
                scopes=json.loads(row.scopes),
                expires_at=min(_timestamp(row.refresh_expires_at), _timestamp(row.expires_at)),
                resource=row.resource,
                subject=row.owner_id,
            )

        return await self._db(load)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        """Rotate both tokens."""

        def exchange(db: Session) -> OAuthToken:
            token_hash = _hash(refresh_token.token)
            row = (
                db.query(McpOAuthGrant)
                .filter(
                    (McpOAuthGrant.refresh_hash == token_hash) | (McpOAuthGrant.previous_refresh_hash == token_hash)
                )
                .first()
            )
            if row is None:
                raise TokenError("invalid_grant", "refresh token does not exist")
            grant = db.query(McpOAuthGrant).filter(
                McpOAuthGrant.id == row.id,
                McpOAuthGrant.refresh_hash == row.refresh_hash,
                McpOAuthGrant.revoked_at.is_(None),
            )
            now = _now()
            changes = {"previous_refresh_hash": row.refresh_hash, "rotated_at": now, "scopes": json.dumps(scopes)}
            return self._issue(db, grant, scopes, changes, now)

        return await self._db(exchange)

    async def load_access_token(self, token: str) -> AccessToken | None:
        """Check a Bearer token. Accounts that are being deleted are refused."""

        def load(db: Session) -> AccessToken | None:
            from app.services.account_deletion import deletion_blocked

            row = db.query(McpOAuthGrant).filter_by(access_hash=_hash(token)).first()
            now = _now()
            if row is None or row.revoked_at is not None or _aware(row.expires_at) < now:
                return None
            if _aware(row.access_expires_at) < now or deletion_blocked(db, row.owner_id):
                return None
            scopes = json.loads(row.scopes)
            if row.reads_unclassified and SCOPE_FULLTEXT in scopes:
                scopes.append(SCOPE_UNCLASSIFIED)
            found = AccessToken(
                token=token,
                client_id=row.client_id,
                scopes=scopes,
                expires_at=_timestamp(row.access_expires_at),
                resource=row.resource,
                subject=row.owner_id,
                claims={"grant_id": row.id},
            )
            if row.last_used_at is None or time.time() - _timestamp(row.last_used_at) > 60:
                row.last_used_at = now
                db.commit()
            return found

        return await self._db(load)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """End the connection the token belongs to."""

        def revoke(db: Session) -> None:
            token_hash = _hash(token.token)
            db.query(McpOAuthGrant).filter(
                (McpOAuthGrant.access_hash == token_hash) | (McpOAuthGrant.refresh_hash == token_hash)
            ).update({"revoked_at": _now()}, synchronize_session=False)
            db.commit()

        await self._db(revoke)
