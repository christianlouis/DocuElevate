"""API endpoints for managing personal API tokens.

Provides CRUD operations so users can create, list, and revoke tokens
that grant programmatic access to the DocuElevate API (e.g. webhook
uploads, scripted integrations).

Tokens use ``secrets.token_urlsafe`` from the Python standard library
(no extra dependencies) and are prefixed with ``de_`` for easy
identification.  Only a PBKDF2-HMAC-SHA256 hash is persisted; the
plaintext is returned exactly once at creation time.
"""

import hashlib
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ApiToken
from app.utils.audit_service import record_change
from app.utils.times import as_utc
from app.utils.token_scopes import ALL, MAX_SCOPED_DAYS, parse_scopes, validate_scopes
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api-tokens", tags=["api-tokens"])

DbSession = Annotated[Session, Depends(get_db)]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Prefix prepended to every generated token for easy identification.
TOKEN_PREFIX = "de_"
#: Number of random bytes for the token body (32 → 43 URL-safe chars).
TOKEN_BYTES = 32
#: PBKDF2 iteration count for hashing API tokens.
TOKEN_HASH_ITERATIONS = 100_000
#: PBKDF2 salt for API token hashing (not secret, but fixed for determinism).
TOKEN_HASH_SALT = b"api-token-v1"

#: Name prefix used for tokens created by the mobile app flow.
MOBILE_TOKEN_PREFIX = "Mobile App"


# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------


def _get_owner_id(request: Request) -> str:
    """Return the current user's owner ID, raising 401 if unauthenticated."""
    owner_id = get_current_owner_id(request)
    if not owner_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return owner_id


CurrentOwner = Annotated[str, Depends(_get_owner_id)]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def generate_api_token() -> str:
    """Generate a new API token with the ``de_`` prefix.

    Returns:
        A URL-safe random token string, e.g. ``de_Ab3xY…``.
    """
    return TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token: str) -> str:
    """Return a PBKDF2-HMAC-SHA256 hex digest of *token*.

    Args:
        token: The plaintext API token.

    Returns:
        64-character lowercase hex string.
    """
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        token.encode("utf-8"),
        TOKEN_HASH_SALT,
        TOKEN_HASH_ITERATIONS,
    )
    return dk.hex()


def _token_to_dict(t: ApiToken) -> dict[str, Any]:
    """Convert an ``ApiToken`` ORM instance to a serialisable dict."""
    return {
        "id": t.id,
        "name": t.name,
        "token_prefix": t.token_prefix,
        "is_active": t.is_active,
        "last_used_at": as_utc(t.last_used_at),
        "last_used_ip": t.last_used_ip,
        "created_at": as_utc(t.created_at),
        "revoked_at": as_utc(t.revoked_at),
        "expires_at": as_utc(t.expires_at),
        "scopes": parse_scopes(getattr(t, "scopes", None)),
    }


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------


class TokenCreate(BaseModel):
    """Schema for creating a new API token."""

    name: str = Field(..., min_length=1, max_length=255, description="Human-readable label for the token")
    expires_in_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,  # Maximum 10 years; keeps tokens from being effectively permanent while allowing long-lived CI/CD tokens.
        description="Optional lifetime in days. If omitted the token never expires.",
    )
    scopes: list[str] | None = Field(
        default=None,
        description=(
            'What the token may do (#1580), e.g. ["read", "tax:read"]. Omitted = ["*"] (everything you may do). '
            f'A token without "*" needs a lifetime of at most {MAX_SCOPED_DAYS} days.'
        ),
    )


class TokenResponse(BaseModel):
    """Schema returned when listing tokens (plaintext is never included)."""

    id: int
    name: str
    token_prefix: str
    is_active: bool
    last_used_at: datetime | None
    last_used_ip: str | None
    created_at: datetime | None
    revoked_at: datetime | None
    expires_at: datetime | None
    scopes: list[str] = Field(default_factory=lambda: [ALL])

    model_config = {"from_attributes": True}


class TokenCreatedResponse(TokenResponse):
    """Schema returned once at creation time — includes the full plaintext token."""

    token: str = Field(..., description="The full API token. Store it securely — it will not be shown again.")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/", status_code=status.HTTP_201_CREATED, response_model=TokenCreatedResponse)
async def create_token(
    request: Request,
    body: TokenCreate,
    owner_id: CurrentOwner,
    db: DbSession,
) -> dict[str, Any]:
    """Create a new personal API token.

    The full token is returned **only once** in the response.  Subsequent
    ``GET`` requests will only show the prefix for identification.
    """
    try:
        scopes = validate_scopes(body.scopes) if body.scopes is not None else [ALL]
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from None
    if ALL not in scopes and (body.expires_in_days is None or body.expires_in_days > MAX_SCOPED_DAYS):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"A token with limited scopes needs a lifetime of 1 to {MAX_SCOPED_DAYS} days",
        )
    plaintext = generate_api_token()
    token_hash_value = hash_token(plaintext)
    prefix = plaintext[:12]  # "de_" prefix + 9 random chars = 12 chars total

    expires_at = None
    if body.expires_in_days is not None:
        expires_at = datetime.now(timezone.utc) + timedelta(days=body.expires_in_days)

    db_token = ApiToken(
        owner_id=owner_id,
        name=body.name,
        token_hash=token_hash_value,
        token_prefix=prefix,
        expires_at=expires_at,
        scopes=json.dumps(scopes),
    )
    try:
        db.add(db_token)
        db.commit()
        db.refresh(db_token)
    except Exception:
        db.rollback()
        raise

    logger.info("API token created: id=%s owner=%s name=%r scopes=%s", db_token.id, owner_id, body.name, scopes)
    record_change(
        db,
        request,
        action="api_token.create",
        resource_type="api_token",
        resource_id=db_token.id,
        details={"scopes": scopes},
    )

    return {
        "id": db_token.id,
        "name": db_token.name,
        "token_prefix": db_token.token_prefix,
        "is_active": db_token.is_active,
        "last_used_at": as_utc(db_token.last_used_at),
        "last_used_ip": db_token.last_used_ip,
        "created_at": as_utc(db_token.created_at),
        "revoked_at": as_utc(db_token.revoked_at),
        "expires_at": as_utc(db_token.expires_at),
        "scopes": scopes,
        "token": plaintext,
    }


@router.get("/", response_model=list[TokenResponse])
async def list_tokens(
    owner_id: CurrentOwner,
    db: DbSession,
) -> list[dict[str, Any]]:
    """List non-mobile API tokens for the authenticated user.

    Mobile tokens (whose names start with ``"Mobile App"``) are excluded
    from this list; they are managed on the dedicated Devices page via
    ``GET /api/api-tokens/mobile``.
    """
    tokens = (
        db.query(ApiToken)
        .filter(
            ApiToken.owner_id == owner_id,
            ~ApiToken.name.startswith(MOBILE_TOKEN_PREFIX),
        )
        .order_by(ApiToken.created_at.desc())
        .all()
    )
    return [_token_to_dict(t) for t in tokens]


@router.get("/current")
async def current_token(request: Request, owner_id: CurrentOwner, db: DbSession) -> dict[str, Any]:
    """Return name, scopes and expiry of the token that makes this request (any token may call it).

    Agents and the MCP server use it to report what they are allowed to do. 404 for a session login.
    """
    user = getattr(request.state, "api_token_user", None)
    token_id = user.get("_api_token_id") if isinstance(user, dict) else None
    token = (
        db.query(ApiToken).filter(ApiToken.id == token_id, ApiToken.owner_id == owner_id).first() if token_id else None
    )
    if token is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This request was not made with an API token")
    return {"name": token.name, "scopes": parse_scopes(token.scopes), "expires_at": token.expires_at}


@router.get("/mobile", response_model=list[TokenResponse])
async def list_mobile_tokens(
    owner_id: CurrentOwner,
    db: DbSession,
) -> list[dict[str, Any]]:
    """List mobile API tokens for the authenticated user.

    Returns tokens whose names start with ``"Mobile App"`` — these are
    created via the mobile SSO flow or QR code login.
    """
    tokens = (
        db.query(ApiToken)
        .filter(
            ApiToken.owner_id == owner_id,
            ApiToken.name.startswith(MOBILE_TOKEN_PREFIX),
        )
        .order_by(ApiToken.created_at.desc())
        .all()
    )
    return [_token_to_dict(t) for t in tokens]


@router.delete("/{token_id}", status_code=status.HTTP_200_OK)
async def revoke_or_delete_token(
    request: Request,
    token_id: int,
    owner_id: CurrentOwner,
    db: DbSession,
) -> dict[str, str]:
    """Revoke or permanently delete an API token.

    * **Active token** – soft-revoked: the row is kept for audit purposes
      but marked inactive with a ``revoked_at`` timestamp.
    * **Already-revoked token** – hard-deleted: the row is permanently
      removed from the database.
    """
    db_token = db.query(ApiToken).filter(ApiToken.id == token_id, ApiToken.owner_id == owner_id).first()
    if not db_token:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found")

    if db_token.is_active:
        # Soft-revoke the active token.
        try:
            db_token.is_active = False
            db_token.revoked_at = datetime.now(timezone.utc)
            db.commit()
        except Exception:
            db.rollback()
            raise
        logger.info("API token revoked: id=%s owner=%s", token_id, owner_id)
        record_change(db, request, action="api_token.revoke", resource_type="api_token", resource_id=token_id)
        return {"detail": "Token revoked"}

    # Hard-delete an already-revoked token.
    try:
        db.delete(db_token)
        db.commit()
    except Exception:
        db.rollback()
        raise
    logger.info("API token permanently deleted: id=%s owner=%s", token_id, owner_id)
    record_change(db, request, action="api_token.delete", resource_type="api_token", resource_id=token_id)
    return {"detail": "Token deleted"}


@router.post("/{token_id}/reactivate", status_code=status.HTTP_200_OK, response_model=TokenResponse)
async def reactivate_token(
    request: Request,
    token_id: int,
    owner_id: CurrentOwner,
    db: DbSession,
) -> dict[str, Any]:
    """Reactivate a previously revoked API token.

    Clears the ``revoked_at`` timestamp and sets ``is_active`` back to
    ``True``.  The token can be used for authentication again immediately.
    If the token had an ``expires_at`` in the past the caller should
    consider re-creating a new token instead.
    """
    db_token = db.query(ApiToken).filter(ApiToken.id == token_id, ApiToken.owner_id == owner_id).first()
    if not db_token:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found")

    if db_token.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Token is already active")

    try:
        db_token.is_active = True
        db_token.revoked_at = None
        db.commit()
        db.refresh(db_token)
    except Exception:
        db.rollback()
        raise

    logger.info("API token reactivated: id=%s owner=%s", token_id, owner_id)
    record_change(db, request, action="api_token.reactivate", resource_type="api_token", resource_id=token_id)
    return _token_to_dict(db_token)
