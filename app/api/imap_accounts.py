"""API endpoints for managing per-user IMAP ingestion accounts.

Provides CRUD operations for a user's IMAP accounts, quota enforcement
against their subscription plan's ``max_mailboxes`` limit, and a
test-connection endpoint so users can verify credentials before saving.
"""

import logging
import secrets
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import IntegrationType, UserImapAccount, UserIntegration
from app.services.mailbox_preview import MailboxUnavailable, preview_mailbox
from app.utils import mail_collect, mail_oauth
from app.utils.allowed_types import ALL_CATEGORIES
from app.utils.encryption import decrypt_value, encrypt_value
from app.utils.i18n import detect_language, translate
from app.utils.imap import test_imap_connection
from app.utils.network import find_blocked_integration_host
from app.utils.subscription import get_tier, get_user_tier_id
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/imap-accounts", tags=["imap-accounts"])

DbSession = Annotated[Session, Depends(get_db)]

# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------


def _get_owner_id(request: Request) -> str:
    """Return the current user's owner ID, raising 401 if unauthenticated."""
    owner_id = get_current_owner_id(request)
    if owner_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return owner_id


CurrentOwner = Annotated[str, Depends(_get_owner_id)]


# ---------------------------------------------------------------------------
# Quota helpers
# ---------------------------------------------------------------------------

_FREE_TIER_ID = "free"


def _get_max_mailboxes(tier: dict[str, Any]) -> int | None:
    """Return the maximum number of IMAP accounts allowed by *tier*.

    Returns:
        ``None``  — unlimited (paid tiers with ``max_mailboxes == 0``)
        ``0``     — no mailboxes allowed (free tier)
        positive  — the configured limit
    """
    tier_id: str = tier.get("id", _FREE_TIER_ID)
    max_mb: int = tier.get("max_mailboxes", 0)

    # Free tier: 0 means "no access" (not "unlimited")
    if tier_id == _FREE_TIER_ID:
        return 0

    # Paid tiers: 0 means unlimited
    if max_mb == 0:
        return None

    return max_mb


def _check_quota(db: Session, owner_id: str) -> None:
    """Raise 403 if the user has reached their IMAP account quota."""
    tier_id = get_user_tier_id(db, owner_id)
    tier = get_tier(tier_id, db)
    max_mb = _get_max_mailboxes(tier)

    if max_mb == 0:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=("Your current plan does not include email ingestion. Upgrade to a paid plan to add IMAP accounts."),
        )

    if max_mb is not None:
        current_count = db.query(UserImapAccount).filter(UserImapAccount.owner_id == owner_id).count()
        if current_count >= max_mb:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"You have reached your plan limit of {max_mb} IMAP account(s). "
                    "Please delete an existing account or upgrade your plan."
                ),
            )


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------


class ImapAccountCreate(BaseModel):
    """Schema for creating a new IMAP account."""

    name: str = Field(..., min_length=1, max_length=255, description="Human-readable label")
    host: str = Field(..., min_length=1, max_length=255, description="IMAP server hostname")
    port: int = Field(default=993, ge=1, le=65535, description="IMAP server port")
    username: str = Field(..., min_length=1, max_length=255, description="IMAP login username")
    password: str = Field(..., min_length=1, max_length=1024, description="IMAP login password")
    use_ssl: bool = Field(default=True, description="Use SSL/TLS connection")
    delete_after_process: bool = Field(default=False, description="Delete emails from mailbox after processing")
    is_active: bool = Field(default=True, description="Whether to poll this mailbox")
    keep_mails: bool = Field(default=False, description="Also keep the whole mail a document came with")
    profile_id: int | None = Field(
        default=None,
        description=(
            "ID of the ImapIngestionProfile that controls which attachment types to ingest. "
            "Null inherits the global imap_attachment_filter setting."
        ),
    )


class ImapAccountUpdate(BaseModel):
    """Schema for updating an existing IMAP account (all fields optional)."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    host: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = Field(default=None, min_length=1, max_length=255)
    password: str | None = Field(default=None, min_length=1, max_length=1024)
    use_ssl: bool | None = None
    delete_after_process: bool | None = None
    is_active: bool | None = None
    keep_mails: bool | None = Field(default=None, description="Also keep the whole mail a document came with")
    ai_processing: bool | None = Field(
        default=None, description="Whether AI may read documents of this mailbox (mailboxes with sign-in only)"
    )
    profile_id: int | None = Field(
        default=None,
        description=(
            "ID of the ImapIngestionProfile to use.  "
            "Explicitly sending null clears the override (falls back to global setting)."
        ),
    )


class ImapTestRequest(BaseModel):
    """Schema for testing an IMAP connection without saving it."""

    host: str = Field(..., min_length=1, max_length=255)
    port: int = Field(default=993, ge=1, le=65535)
    username: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=1, max_length=1024)
    use_ssl: bool = Field(default=True)


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------


def _needs_choice(acct: UserImapAccount) -> bool:
    """Return True for a signed-in mailbox that waits for its owner to see the preview and switch it on."""
    return acct.auth_type in mail_oauth.OAUTH_AUTH_TYPES and acct.collect_since is None and not acct.is_active


def _switch_on(acct: UserImapAccount) -> None:
    """Start collecting: the last days and everything new, without changing the mailbox."""
    if acct.collect_since is None:
        acct.collect_since = mail_collect.collect_start()
    acct.delete_after_process = False
    acct.is_active = True


def _to_response(acct: UserImapAccount) -> dict[str, Any]:
    """Serialize a ``UserImapAccount`` row to a response dict.

    Passwords are never included in responses.
    """
    return {
        "id": acct.id,
        "owner_id": acct.owner_id,
        "name": acct.name,
        "host": acct.host,
        "port": acct.port,
        "username": acct.username,
        "use_ssl": acct.use_ssl,
        "auth_type": acct.auth_type or mail_oauth.AUTH_PASSWORD,
        "delete_after_process": acct.delete_after_process,
        "is_active": acct.is_active,
        "profile_id": acct.profile_id,
        "collect_since": acct.collect_since.isoformat() if acct.collect_since else None,
        "ai_processing": bool(acct.ai_processing),
        "keep_mails": bool(acct.keep_mails),
        "needs_choice": _needs_choice(acct),
        "last_checked_at": acct.last_checked_at.isoformat() if acct.last_checked_at else None,
        "last_error": acct.last_error,
        "created_at": acct.created_at.isoformat() if acct.created_at else None,
        "updated_at": acct.updated_at.isoformat() if acct.updated_at else None,
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _provider_key(auth_type: str | None) -> str:
    provider = mail_oauth.provider_for(auth_type)
    return provider.key if provider else ""


def _validate_imap_host(host: str | None) -> None:
    """Reject private or internal IMAP hosts at save time; the poller rejects them too (SSRF protection)."""
    if find_blocked_integration_host("IMAP", {"host": host}):
        logger.warning("SSRF blocked: IMAP account points at private host %s", host)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="IMAP hosts on private or internal networks are not allowed.",
        )


@router.get("/", summary="List IMAP accounts for the current user")
def list_imap_accounts(request: Request, db: DbSession, owner_id: CurrentOwner) -> list[dict[str, Any]]:
    """Return all IMAP accounts belonging to the authenticated user."""
    accounts = db.query(UserImapAccount).filter(UserImapAccount.owner_id == owner_id).order_by(UserImapAccount.id).all()
    return [_to_response(a) for a in accounts]


@router.post("/", status_code=status.HTTP_201_CREATED, summary="Create a new IMAP account")
def create_imap_account(
    request: Request, body: ImapAccountCreate, db: DbSession, owner_id: CurrentOwner
) -> dict[str, Any]:
    """Create a new IMAP ingestion account for the current user.

    Quota is enforced against the user's subscription plan's ``max_mailboxes``
    limit before the account is persisted.
    """
    _check_quota(db, owner_id)
    _validate_imap_host(body.host)

    acct = UserImapAccount(
        owner_id=owner_id,
        name=body.name,
        host=body.host,
        port=body.port,
        username=body.username,
        password=encrypt_value(body.password),
        use_ssl=body.use_ssl,
        delete_after_process=body.delete_after_process,
        is_active=body.is_active,
        keep_mails=body.keep_mails,
        profile_id=body.profile_id,
    )
    try:
        db.add(acct)
        db.commit()
        db.refresh(acct)
    except Exception:
        db.rollback()
        raise

    logger.info("User %s created IMAP account %d (%s)", owner_id, acct.id, body.host)
    return _to_response(acct)


@router.get("/{account_id}", summary="Get a single IMAP account")
def get_imap_account(account_id: int, request: Request, db: DbSession, owner_id: CurrentOwner) -> dict[str, Any]:
    """Return a single IMAP account by ID (must belong to the current user)."""
    acct = (
        db.query(UserImapAccount).filter(UserImapAccount.id == account_id, UserImapAccount.owner_id == owner_id).first()
    )
    if not acct:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="IMAP account not found")
    return _to_response(acct)


@router.put("/{account_id}", summary="Update an IMAP account")
def update_imap_account(
    account_id: int,
    request: Request,
    body: ImapAccountUpdate,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Update an existing IMAP account.  Only provided fields are changed."""
    acct = (
        db.query(UserImapAccount).filter(UserImapAccount.id == account_id, UserImapAccount.owner_id == owner_id).first()
    )
    if not acct:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="IMAP account not found")

    if acct.auth_type in mail_oauth.OAUTH_AUTH_TYPES and any(
        value is not None for value in (body.host, body.port, body.username, body.password, body.use_ssl)
    ):
        # The access token belongs to the provider's server; sending it to another host would leak it.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This mailbox signs in with its provider. Its server and login cannot be changed.",
        )

    if body.delete_after_process and (acct.collect_since is not None or _needs_choice(acct)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="DocuElevate never changes a mailbox that was connected by signing in.",
        )
    if body.ai_processing is not None:
        if acct.auth_type not in mail_oauth.OAUTH_AUTH_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="This setting is only available for mailboxes that were connected by signing in.",
            )
        acct.ai_processing = body.ai_processing

    if body.name is not None:
        acct.name = body.name
    if body.host is not None:
        _validate_imap_host(body.host)
        acct.host = body.host
    if body.port is not None:
        acct.port = body.port
    if body.username is not None:
        acct.username = body.username
    if body.password is not None:
        acct.password = encrypt_value(body.password)
    if body.use_ssl is not None:
        acct.use_ssl = body.use_ssl
    if body.keep_mails is not None:
        acct.keep_mails = body.keep_mails
    if body.delete_after_process is not None:
        acct.delete_after_process = body.delete_after_process
    if body.is_active and _needs_choice(acct):
        _switch_on(acct)  # never the whole mailbox, also when the preview was skipped
    elif body.is_active is not None:
        acct.is_active = body.is_active
    # profile_id: update whenever the field is explicitly present in the request payload
    # (including sending null to clear the override).
    if "profile_id" in body.model_fields_set:
        acct.profile_id = body.profile_id

    # Reset last_error so the next poll gives a fresh result
    acct.last_error = None
    acct.updated_at = datetime.now(timezone.utc)

    try:
        db.commit()
        db.refresh(acct)
    except Exception:
        db.rollback()
        raise

    logger.info("User %s updated IMAP account %d", owner_id, account_id)
    return _to_response(acct)


def _may_revoke_google(db: Session, acct: UserImapAccount) -> bool:
    """Return True when ending the access at Google hurts nothing else.

    Google ends the whole access of the app for that Google account, and Google Drive uses the same app. Which Google
    account a Drive connection belongs to is not stored, so any Drive connection of this owner, or of the instance,
    keeps the access alive. The stored token is deleted in every case. Microsoft offers no way to end one access.
    """
    if acct.auth_type != mail_oauth.AUTH_GOOGLE or not acct.oauth_refresh_token:
        return False
    if settings.google_drive_refresh_token:
        return False
    same_mailbox = (
        db.query(UserImapAccount.id)
        .filter(
            UserImapAccount.id != acct.id,
            UserImapAccount.auth_type == mail_oauth.AUTH_GOOGLE,
            func.lower(UserImapAccount.username) == (acct.username or "").lower(),
        )
        .first()
    )
    drive = (
        db.query(UserIntegration.id)
        .filter(
            UserIntegration.owner_id == acct.owner_id,
            or_(
                UserIntegration.integration_type == IntegrationType.GOOGLE_DRIVE,
                UserIntegration.config.like("%google_drive%"),
            ),
        )
        .first()
    )
    return same_mailbox is None and drive is None


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete an IMAP account")
def delete_imap_account(account_id: int, request: Request, db: DbSession, owner_id: CurrentOwner) -> None:
    """Delete an IMAP account permanently."""
    acct = (
        db.query(UserImapAccount).filter(UserImapAccount.id == account_id, UserImapAccount.owner_id == owner_id).first()
    )
    if not acct:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="IMAP account not found")

    google_token = acct.oauth_refresh_token if _may_revoke_google(db, acct) else None
    try:
        db.delete(acct)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if google_token:
        mail_oauth.revoke_google(google_token)

    logger.info("User %s deleted IMAP account %d", owner_id, account_id)


@router.post("/{account_id}/test", summary="Test an existing IMAP account's connection")
def test_saved_imap_account(account_id: int, request: Request, db: DbSession, owner_id: CurrentOwner) -> dict[str, Any]:
    """Test the connection for an already-saved IMAP account."""
    acct = (
        db.query(UserImapAccount).filter(UserImapAccount.id == account_id, UserImapAccount.owner_id == owner_id).first()
    )
    if not acct:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="IMAP account not found")

    if acct.auth_type in mail_oauth.OAUTH_AUTH_TYPES:
        try:
            secret: str | mail_oauth.XOAuth2Credential = mail_oauth.access_credential(acct, db)
        except mail_oauth.MailOAuthError:
            return {"success": False, "message": mail_oauth.expired_message(_provider_key(acct.auth_type))}
    else:
        secret = decrypt_value(acct.password) if acct.password else ""
    return test_imap_connection(acct.host, acct.port, acct.username, secret, acct.use_ssl)


def _signed_in_account(db: Session, account_id: int, owner_id: str) -> UserImapAccount:
    """Return the owner's mailbox if it was connected by signing in; 404 otherwise."""
    acct = (
        db.query(UserImapAccount).filter(UserImapAccount.id == account_id, UserImapAccount.owner_id == owner_id).first()
    )
    if not acct or acct.auth_type not in mail_oauth.OAUTH_AUTH_TYPES:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="IMAP account not found")
    return acct


@router.post("/{account_id}/preview", summary="Show which attachments a connected mailbox would bring in")
def preview_imap_account(account_id: int, request: Request, db: DbSession, owner_id: CurrentOwner) -> dict[str, Any]:
    """List the attachments of the last days that would be collected. Nothing is stored or changed."""
    acct = _signed_in_account(db, account_id, owner_id)
    rules = mail_collect.MailRules(
        since=mail_collect.collect_start(), own_address=acct.username, ai_processing=bool(acct.ai_processing)
    )
    categories = list(ALL_CATEGORIES)
    if acct.profile_id is not None:
        from app.tasks.imap_tasks import _resolve_categories_for_profile

        categories = _resolve_categories_for_profile(acct.profile_id)
    host, port, username = acct.host, acct.port, acct.username
    try:
        secret = mail_oauth.access_credential(acct, db)
        db.close()  # the mailbox can take a while to answer: do not hold a database connection meanwhile
        found = preview_mailbox(
            host=host, port=port, username=username, secret=secret, rules=rules, categories=categories
        )
    except (mail_oauth.MailOAuthError, MailboxUnavailable) as exc:
        logger.info("Preview of mailbox %s not possible: %s", account_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=translate("mailbox_collect.preview_failed", detect_language(request)),
        ) from exc
    return {**found, "days": mail_collect.COLLECT_DAYS}


class CollectStart(BaseModel):
    """Switch a connected mailbox on after the preview."""

    ai_processing: bool = Field(default=True, description="Whether AI may read documents of this mailbox")


@router.post("/{account_id}/collect", summary="Start collecting attachments from a connected mailbox")
def start_collecting(
    account_id: int, body: CollectStart, request: Request, db: DbSession, owner_id: CurrentOwner
) -> dict[str, Any]:
    """Collect the attachments of the last days and everything new. The mailbox itself is never changed."""
    acct = _signed_in_account(db, account_id, owner_id)
    acct.ai_processing = body.ai_processing
    _switch_on(acct)
    db.commit()
    db.refresh(acct)
    logger.info("User %s started collecting from mailbox %s", owner_id, account_id)
    return _to_response(acct)


@router.post("/test", summary="Test an IMAP connection without saving")
def test_imap_connection_endpoint(request: Request, body: ImapTestRequest, owner_id: CurrentOwner) -> dict[str, Any]:
    """Test IMAP credentials without persisting anything.

    Useful for the "Test connection" button in the UI before the user saves
    a new account.
    """
    return test_imap_connection(body.host, body.port, body.username, body.password, body.use_ssl)


@router.get("/quota/", summary="Get IMAP account quota information for the current user")
def get_imap_quota(request: Request, db: DbSession, owner_id: CurrentOwner) -> dict[str, Any]:
    """Return the user's current IMAP account usage vs. their plan quota."""
    tier_id = get_user_tier_id(db, owner_id)
    tier = get_tier(tier_id, db)
    max_mb = _get_max_mailboxes(tier)
    current_count = db.query(UserImapAccount).filter(UserImapAccount.owner_id == owner_id).count()

    return {
        "current_count": current_count,
        "max_mailboxes": max_mb,  # None = unlimited, 0 = not allowed
        "can_add": max_mb is None or (max_mb > 0 and current_count < max_mb),
        "tier_id": tier_id,
        "tier_name": tier.get("name", tier_id),
    }


# ---------------------------------------------------------------------------
# Sign in with Microsoft or Google (OAuth / XOAUTH2, #1704, #1705)
# ---------------------------------------------------------------------------

_SESSION_KEY = "imap_oauth"
_PAGE = "/imap-accounts"


MailProviderKey = Literal["microsoft", "google"]


class MailOAuthStart(BaseModel):
    """Start a mailbox sign-in for a new mailbox, or sign an existing one in again."""

    name: str | None = Field(default=None, min_length=1, max_length=255, description="Label for a new mailbox")
    account_id: int | None = Field(default=None, gt=0, description="Existing mailbox of this provider to sign in again")


MicrosoftOAuthStart = MailOAuthStart  # backwards-compatible name


@router.get("/oauth/{provider}/status", summary="Whether mailbox sign-in with this provider is available")
def mail_oauth_status(provider: MailProviderKey, owner_id: CurrentOwner) -> dict[str, Any]:
    """Tell the UI whether to show "Connect Microsoft mailbox" or "Connect Gmail"."""
    return {"configured": mail_oauth.configured(provider), "callback_path": mail_oauth.callback_path(provider)}


@router.post("/oauth/{provider}/start", summary="Start signing in to a Microsoft or Gmail mailbox")
def start_mail_oauth(
    provider: MailProviderKey, request: Request, body: MailOAuthStart, db: DbSession, owner_id: CurrentOwner
) -> dict[str, str]:
    """Create a one-time, owner-bound sign-in and return the provider's authorize URL."""
    info = mail_oauth.PROVIDERS[provider]
    if not mail_oauth.configured(provider):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{info.label} sign-in is not configured")
    login_hint = ""
    if body.account_id is not None:
        acct = (
            db.query(UserImapAccount)
            .filter(UserImapAccount.id == body.account_id, UserImapAccount.owner_id == owner_id)
            .first()
        )
        if not acct or acct.auth_type != info.auth_type:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="IMAP account not found")
        login_hint = acct.username or ""
    else:
        _check_quota(db, owner_id)

    state = secrets.token_urlsafe(32)
    redirect = mail_oauth.redirect_uri(str(request.base_url), provider)
    try:
        mail_oauth.store_transaction(
            state,
            {
                "provider": provider,
                "owner_id": owner_id,
                "account_id": body.account_id,
                "name": body.name,
                "redirect_uri": redirect,
            },
        )
    except mail_oauth.MailOAuthTransactionUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    request.session[_SESSION_KEY] = {"state": state, "owner_id": owner_id, "provider": provider}
    try:
        url = mail_oauth.authorize_url(provider, redirect=redirect, state=state, login_hint=login_hint)
    except mail_oauth.MailOAuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Sign-in is not configured") from exc
    return {"authorize_url": url}


def _back(result: str, account_id: int | None = None) -> RedirectResponse:
    """Redirect to the mailbox page with a fixed result key (never provider text) and the mailbox to choose for."""
    choose = f"&choose={int(account_id)}" if account_id is not None else ""
    return RedirectResponse(url=f"{_PAGE}?oauth={result}{choose}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/oauth/{provider}/callback", include_in_schema=False)
def mail_oauth_callback(
    provider: MailProviderKey,
    request: Request,
    db: DbSession,
    owner_id: CurrentOwner,
    state: str = "",
    code: str = "",
    error: str = "",
) -> RedirectResponse:
    """Finish the sign-in: check state, owner and provider, exchange the code, save the mailbox."""
    info = mail_oauth.PROVIDERS[provider]
    pending_session = request.session.pop(_SESSION_KEY, None) or {}
    if (
        not state
        or not isinstance(pending_session, dict)
        or not secrets.compare_digest(state, str(pending_session.get("state", "")))
        or not secrets.compare_digest(owner_id, str(pending_session.get("owner_id", "")))
        or str(pending_session.get("provider", mail_oauth.MICROSOFT)) != provider
    ):
        return _back("invalid")
    try:
        pending = mail_oauth.consume_transaction(state)
    except mail_oauth.MailOAuthTransactionUnavailable:
        return _back("unavailable")
    if (
        not pending
        or not secrets.compare_digest(owner_id, str(pending.get("owner_id", "")))
        or str(pending.get("provider", mail_oauth.MICROSOFT)) != provider
    ):
        return _back("invalid")
    if error or not code:
        # The user cancelled or the provider refused; the provider's text is not echoed back.
        return _back("cancelled")

    try:
        tokens = mail_oauth.exchange_code(provider, code=code, redirect=str(pending.get("redirect_uri", "")))
    except mail_oauth.MailOAuthError:
        return _back("failed")
    email = tokens["email"]
    if not email:
        return _back("no_email")

    account_id = pending.get("account_id")
    if account_id is not None:
        acct = (
            db.query(UserImapAccount)
            .filter(UserImapAccount.id == int(account_id), UserImapAccount.owner_id == owner_id)
            .first()
        )
        if not acct or acct.auth_type != info.auth_type:
            return _back("invalid")
        if acct.username.lower() != email.lower():
            # Signing in again with a different account would silently switch the mailbox.
            return _back("other_account")
    else:
        acct = (
            db.query(UserImapAccount)
            .filter(
                UserImapAccount.owner_id == owner_id,
                UserImapAccount.auth_type == info.auth_type,
                UserImapAccount.username == email,
            )
            .first()
        )
        if acct is None:
            try:
                _check_quota(db, owner_id)
            except HTTPException:
                return _back("quota")
            acct = UserImapAccount(
                owner_id=owner_id,
                name=(pending.get("name") or email)[:255],
                host=info.imap_host,
                port=info.imap_port,
                username=email,
                password=None,
                use_ssl=True,
                auth_type=info.auth_type,
                delete_after_process=False,
                is_active=False,  # nothing is read before the owner has seen the preview and switched it on
            )
            db.add(acct)

    mail_oauth.store_tokens(
        acct,
        access_token=tokens["access_token"],
        refresh_token=tokens["refresh_token"],
        expires_at=tokens["expires_at"],
    )
    acct.last_error = None
    acct.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    logger.info("User %s connected %s mailbox account %s", owner_id, info.label, acct.id)
    return _back("choose", acct.id) if _needs_choice(acct) else _back("connected")
