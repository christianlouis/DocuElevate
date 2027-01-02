import hashlib
import inspect
import logging
import os
import pathlib
from datetime import datetime, timezone
from functools import wraps
from urllib.parse import urlencode, urlparse

from authlib.integrations.base_client.errors import MismatchingStateError
from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse

from app.config import settings
from app.database import get_db
from app.middleware.audit_log import get_client_ip
from app.middleware.rate_limit import check_auth_rate_limit

# Conditional imports: only used when multi_user_enabled=True. Imported here at
# module level (not inside auth()) so they don't incur repeated import overhead.
# Guards at call-sites ensure they are never *called* in single-user mode.
from app.models import LocalUser as _LocalUser
from app.models import UserProfile as _UserProfile
from app.services import login_links, login_tickets, second_factor
from app.services.referrals import note_new_sign_in
from app.services.tribe_invitations import connect_login, finish_pending_invitation, signed_in_as_profile
from app.utils.apple_signin import apple_client_secret, apple_sign_in_configured
from app.utils.branding import register_brand
from app.utils.features import home_mode, legal_pages_enabled
from app.utils.i18n import detect_language
from app.utils.i18n import translate as _translate
from app.utils.local_auth import build_session_user as _build_session_user
from app.utils.local_auth import verify_password as _verify_password
from app.utils.token_scopes import TokenScopeDenied

logger = logging.getLogger(__name__)

oauth = OAuth()

AUTH_ENABLED = settings.auth_enabled

#: Session key of the ticket for a password that waits for the second factor, and the page that asks for it (#1710).
SECOND_FACTOR_KEY = "second_factor_ticket"
SECOND_FACTOR_PATH = "/login/second-factor"
#: Messages other pages may show on the sign-in page, by translation key.
LOGIN_ERROR_KEYS = frozenset(
    {
        "auth.passkey_failed",
        "auth.second_factor_expired",
        "auth.too_many_attempts",
        "auth.verify_link_invalid",
        "auth.signup_code_first",
        "auth.signup_no_account",
    }
)
#: Messages of provider sign-ins that come as English text, by translation key.
_LOGIN_ERROR_TEXTS = {
    "Social login failed. Please try again.": "auth.social_failed",
    "Could not retrieve email from provider": "auth.social_no_email",
    "Account unavailable": "auth.account_unavailable",
}

# Set up templates for authentication
templates_dir = pathlib.Path(__file__).parents[1] / "frontend" / "templates"
templates = Jinja2Templates(directory=str(templates_dir))
register_brand(templates)
templates.env.globals["_"] = lambda key, **kwargs: _translate(key, "en", **kwargs)

# Configure OAuth provider if credentials are provided
OAUTH_CONFIGURED = False
OAUTH_PROVIDER_NAME = "Single Sign-On"

# Social login providers that are enabled and registered
SOCIAL_PROVIDERS: dict[str, dict[str, str]] = {}


# ---------------------------------------------------------------------------
# Helpers for dynamic (re-)registration of OAuth providers
# ---------------------------------------------------------------------------


def _register_oauth_client(name: str, **kwargs: object) -> None:
    """Register (or re-register) an authlib OAuth client, clearing any cached instance.

    authlib caches the constructed client object in ``oauth._clients`` after the
    first ``register()`` call.  Subsequent ``register()`` calls overwrite the
    registry entry but the stale cached client is still returned by
    ``create_client()`` / ``__getattr__``.  Popping the name from ``_clients``
    before re-registering ensures the new credentials are picked up immediately.

    Args:
        name: Provider name (e.g. ``"google"``, ``"github"``).
        **kwargs: Keyword arguments forwarded verbatim to ``oauth.register()``.
    """
    oauth._clients.pop(name, None)
    oauth.register(name, **kwargs)


def _dropbox_userinfo_compliance_fix(client, user_cls, token, data):
    """Normalize Dropbox userinfo response for authlib compatibility.

    Dropbox's /2/users/get_current_account returns a non-standard response
    format. This compliance fix normalizes the response data — the HTTP
    method (POST) is handled by authlib's compliance infrastructure.

    Args:
        client: The OAuth client instance (required by authlib compliance fix interface).
        user_cls: The user class (required by authlib compliance fix interface).
        token: The OAuth token dict.
        data: The raw userinfo response dict from Dropbox.

    Returns:
        The normalized userinfo dict with ``sub`` and ``name`` fields.
    """
    # Dropbox returns account_id instead of sub
    if "account_id" in data and "sub" not in data:
        data["sub"] = data["account_id"]
    # Normalize name field
    name_info = data.get("name", {})
    if isinstance(name_info, dict) and "display_name" in name_info:
        data["name"] = name_info["display_name"]
    return data


def _setup_social_providers() -> None:
    """Register all configured OAuth / social-login providers from current settings.

    This function is **idempotent**: it clears ``SOCIAL_PROVIDERS``,
    ``OAUTH_CONFIGURED``, and ``OAUTH_PROVIDER_NAME`` before rebuilding them,
    and calls :func:`_register_oauth_client` (which also clears the authlib
    client cache) so that credential changes in the database are reflected
    without an application restart.

    Can safely be called multiple times, e.g. after a settings reload.
    """
    global OAUTH_CONFIGURED, OAUTH_PROVIDER_NAME

    SOCIAL_PROVIDERS.clear()
    OAUTH_CONFIGURED = False
    OAUTH_PROVIDER_NAME = "Single Sign-On"

    if not AUTH_ENABLED:
        return

    # --- Authentik / OIDC ---
    if settings.authentik_client_id and settings.authentik_client_secret:
        _register_oauth_client(
            "authentik",
            client_id=settings.authentik_client_id,
            client_secret=settings.authentik_client_secret,
            server_metadata_url=settings.authentik_config_url,
            client_kwargs={"scope": "openid profile email"},
        )
        OAUTH_CONFIGURED = True
        OAUTH_PROVIDER_NAME = settings.oauth_provider_name or "Authentik SSO"

    # --- Social Login Providers ---

    # Google
    if settings.social_auth_google_enabled:
        _google_client_id = settings.social_auth_google_client_id
        _google_client_secret = settings.social_auth_google_client_secret
        if settings.social_auth_google_use_global_credentials and not (_google_client_id and _google_client_secret):
            _google_client_id = settings.google_drive_client_id
            _google_client_secret = settings.google_drive_client_secret

        if _google_client_id and _google_client_secret:
            _register_oauth_client(
                "google",
                client_id=_google_client_id,
                client_secret=_google_client_secret,
                server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
                client_kwargs={"scope": "openid profile email"},
            )
            SOCIAL_PROVIDERS["google"] = {"name": "Google", "icon": "fab fa-google", "color": "red"}
            logger.info("Social login provider registered: Google")
        else:
            logger.warning("SOCIAL_AUTH_GOOGLE_ENABLED=true but client ID/secret not configured")

    # Microsoft
    if settings.social_auth_microsoft_enabled:
        _microsoft_client_id = settings.social_auth_microsoft_client_id
        _microsoft_client_secret = settings.social_auth_microsoft_client_secret
        if settings.social_auth_microsoft_use_global_credentials and not (
            _microsoft_client_id and _microsoft_client_secret
        ):
            _microsoft_client_id = settings.onedrive_client_id
            _microsoft_client_secret = settings.onedrive_client_secret

        if _microsoft_client_id and _microsoft_client_secret:
            tenant = settings.social_auth_microsoft_tenant or "common"
            _register_oauth_client(
                "microsoft",
                client_id=_microsoft_client_id,
                client_secret=_microsoft_client_secret,
                server_metadata_url=f"https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration",
                client_kwargs={"scope": "openid profile email"},
            )
            SOCIAL_PROVIDERS["microsoft"] = {"name": "Microsoft", "icon": "fab fa-microsoft", "color": "blue"}
            logger.info("Social login provider registered: Microsoft (tenant=%s)", tenant)
        else:
            logger.warning("SOCIAL_AUTH_MICROSOFT_ENABLED=true but client ID/secret not configured")

    # Apple
    if settings.social_auth_apple_enabled:
        if apple_sign_in_configured():
            _register_oauth_client(
                "apple",
                client_id=settings.social_auth_apple_client_id,
                server_metadata_url="https://appleid.apple.com/.well-known/openid-configuration",
                # Apple answers with a POST when name or email are requested (apple_callback_post).
                authorize_params={"response_mode": "form_post"},
                client_kwargs={"scope": "openid name email", "token_endpoint_auth_method": "client_secret_post"},
            )
            SOCIAL_PROVIDERS["apple"] = {"name": "Apple", "icon": "fab fa-apple", "color": "gray"}
            logger.info("Social login provider registered: Apple")
        else:
            logger.warning(
                "SOCIAL_AUTH_APPLE_ENABLED=true but client ID, team ID, key ID or private key not configured"
            )

    # Dropbox
    if settings.social_auth_dropbox_enabled:
        _dropbox_client_id = settings.social_auth_dropbox_client_id
        _dropbox_client_secret = settings.social_auth_dropbox_client_secret
        if settings.social_auth_dropbox_use_global_credentials and not (_dropbox_client_id and _dropbox_client_secret):
            _dropbox_client_id = settings.dropbox_app_key
            _dropbox_client_secret = settings.dropbox_app_secret

        if _dropbox_client_id and _dropbox_client_secret:
            _register_oauth_client(
                "dropbox",
                client_id=_dropbox_client_id,
                client_secret=_dropbox_client_secret,
                authorize_url="https://www.dropbox.com/oauth2/authorize",
                access_token_url="https://api.dropboxapi.com/oauth2/token",
                userinfo_endpoint="https://api.dropboxapi.com/2/users/get_current_account",
                userinfo_compliance_fix=_dropbox_userinfo_compliance_fix,
                client_kwargs={
                    "token_endpoint_auth_method": "client_secret_post",
                    "token_access_type": "offline",
                },
            )
            SOCIAL_PROVIDERS["dropbox"] = {"name": "Dropbox", "icon": "fab fa-dropbox", "color": "blue"}
            logger.info("Social login provider registered: Dropbox")
        else:
            logger.warning("SOCIAL_AUTH_DROPBOX_ENABLED=true but client ID/secret not configured")

    # GitHub
    if settings.social_auth_github_enabled:
        if settings.social_auth_github_client_id and settings.social_auth_github_client_secret:
            _register_oauth_client(
                "github",
                client_id=settings.social_auth_github_client_id,
                client_secret=settings.social_auth_github_client_secret,
                authorize_url="https://github.com/login/oauth/authorize",
                access_token_url="https://github.com/login/oauth/access_token",
                userinfo_endpoint="https://api.github.com/user",
                client_kwargs={"scope": "read:user user:email"},
            )
            SOCIAL_PROVIDERS["github"] = {"name": "GitHub", "icon": "fab fa-github", "color": "gray"}
            logger.info("Social login provider registered: GitHub")
        else:
            logger.warning("SOCIAL_AUTH_GITHUB_ENABLED=true but client ID/secret not configured")

    # Keycloak
    if settings.social_auth_keycloak_enabled:
        _kc_server = settings.social_auth_keycloak_server_url
        _kc_realm = settings.social_auth_keycloak_realm
        if (
            settings.social_auth_keycloak_client_id
            and settings.social_auth_keycloak_client_secret
            and _kc_server
            and _kc_realm
        ):
            _kc_base = f"{_kc_server.rstrip('/')}/realms/{_kc_realm}"
            _register_oauth_client(
                "keycloak",
                client_id=settings.social_auth_keycloak_client_id,
                client_secret=settings.social_auth_keycloak_client_secret,
                server_metadata_url=f"{_kc_base}/.well-known/openid-configuration",
                client_kwargs={"scope": "openid profile email"},
            )
            SOCIAL_PROVIDERS["keycloak"] = {"name": "Keycloak", "icon": "fas fa-key", "color": "gray"}
            logger.info("Social login provider registered: Keycloak (realm=%s)", _kc_realm)
        else:
            logger.warning("SOCIAL_AUTH_KEYCLOAK_ENABLED=true but required settings not configured")

    # Generic OAuth2
    if settings.social_auth_generic_oauth2_enabled:
        if (
            settings.social_auth_generic_oauth2_client_id
            and settings.social_auth_generic_oauth2_client_secret
            and settings.social_auth_generic_oauth2_authorize_url
            and settings.social_auth_generic_oauth2_token_url
        ):
            _register_oauth_client(
                "generic_oauth2",
                client_id=settings.social_auth_generic_oauth2_client_id,
                client_secret=settings.social_auth_generic_oauth2_client_secret,
                authorize_url=settings.social_auth_generic_oauth2_authorize_url,
                access_token_url=settings.social_auth_generic_oauth2_token_url,
                userinfo_endpoint=settings.social_auth_generic_oauth2_userinfo_url,
                client_kwargs={"scope": settings.social_auth_generic_oauth2_scope},
            )
            _generic_name = settings.social_auth_generic_oauth2_name or "OAuth2"
            SOCIAL_PROVIDERS["generic_oauth2"] = {
                "name": _generic_name,
                "icon": "fas fa-sign-in-alt",
                "color": "indigo",
            }
            logger.info("Social login provider registered: Generic OAuth2")
        else:
            logger.warning("SOCIAL_AUTH_GENERIC_OAUTH2_ENABLED=true but required settings not configured")


def refresh_social_providers() -> None:
    """Re-register all OAuth providers from the *current* settings object.

    Call this after loading or reloading settings from the database so that
    providers configured (or updated) through the admin UI take effect
    immediately — **no application restart required**.

    This function is safe to call multiple times and is idempotent.
    """
    logger.info("Refreshing social login provider registrations from current settings")
    _setup_social_providers()


# Perform the initial registration from environment / default settings at
# import time.  The lifespan hook and settings_sync will call
# refresh_social_providers() again after DB settings are loaded so that
# any providers configured only in the database are also active.
_setup_social_providers()

router = APIRouter()


def _deletion_fenced(request: Request, user, db=None) -> bool:
    if not isinstance(user, dict):
        return False
    # Some lightweight unit-test requests provide only headers/session in
    # their ASGI scope.  Accessing ``Request.url`` then raises KeyError for
    # the missing path; a missing path cannot be the account endpoint.
    request_path = ""
    request_scope = getattr(request, "scope", None)
    if isinstance(request_scope, dict):
        request_path = request_scope.get("path", "")
    if not request_path:
        try:
            request_path = getattr(request.url, "path", "")
        except (AttributeError, KeyError):
            request_path = ""
    if str(request_path).rstrip("/") == "/api/account" and request.method in {"GET", "DELETE"}:
        return False
    from app.utils.user_scope import _owner_id_from_user

    owner = _owner_id_from_user(user)
    if not owner:
        return False
    from app.database import SessionLocal
    from app.models import AccountDeletionTombstone
    from app.services.account_deletion import tombstone_key

    session = db or SessionLocal()
    try:
        row = (
            session.query(AccountDeletionTombstone)
            .filter(
                AccountDeletionTombstone.owner_id == tombstone_key(owner),
                AccountDeletionTombstone.status.in_(["deleting", "deleted", "failed"]),
            )
            .first()
        )
        return row is not None and getattr(row, "status", None) in {"deleting", "deleted", "failed"}
    except Exception:
        logger.warning("Could not verify account deletion fence", exc_info=True)
        return True
    finally:
        if db is None:
            session.close()


# Ways to sign in that may carry admin rights while ADMIN_REQUIRES_SSO is on: the provider, and the
# one-time password an operator creates in a shell for the day the provider is down.
_ADMIN_SIGN_IN_METHODS = frozenset({"oidc", "emergency"})


def _may_be_admin(user: dict) -> bool:
    """Return whether the way *user* signed in may carry admin rights."""
    return settings.admin_requires_sso is not True or user.get("auth_method") in _ADMIN_SIGN_IN_METHODS


def _limit_admin_rights(user: dict) -> dict:
    """Return *user*, without admin rights when this way of signing in may not carry them."""
    if user.get("is_admin") and not _may_be_admin(user):
        logger.info("[SECURITY] ADMIN_RIGHTS_WITHHELD method=%s", user.get("auth_method") or "unknown")
        return {**user, "is_admin": False}
    return user


def _needs_provider_for_admin(request: Request, url_path: str) -> bool:
    """Return whether somebody opens an admin page who did not sign in through the provider."""
    if request.method != "GET" or not (url_path == "/admin" or url_path.startswith("/admin/")):
        return False
    user = request.session.get("user")
    return OAUTH_CONFIGURED and isinstance(user, dict) and not _may_be_admin(user)


def get_current_user(request: Request):
    # Check for Bearer token auth first (API tokens)
    api_user = getattr(request.state, "api_token_user", None)
    if isinstance(api_user, dict):
        if _deletion_fenced(request, api_user):
            return None
        logger.debug("[AUTH] get_current_user: resolved from API token (user_id=%s)", api_user.get("id"))
        return api_user
    session_user = request.session.get("user")
    if session_user:
        # Validate server-side session if a session token is present
        session_token = request.session.get("_session_token")
        if settings.auth_enabled and not session_token:
            logger.debug("[AUTH] get_current_user: untracked multi-user session rejected")
            request.session.pop("user", None)
            return None
        if session_token:
            try:
                from app.database import SessionLocal
                from app.utils.session_manager import validate_session

                db = SessionLocal()
                try:
                    valid = validate_session(db, session_token)
                    if not valid:
                        logger.debug("[AUTH] get_current_user: server-side session invalid — clearing")
                        request.session.pop("user", None)
                        request.session.pop("_session_token", None)
                        return None
                finally:
                    db.close()
            except Exception:
                # A session cannot be trusted when its revocation record is
                # unavailable; fail closed instead of falling back to the
                # signed cookie alone. Deny only this request and keep the
                # cookie: a short database outage must not log everyone out,
                # and the next request is validated again.
                logger.warning("[AUTH] get_current_user: session validation unavailable, request denied")
                logger.debug("[AUTH] get_current_user: session validation error", exc_info=True)
                return None
        logger.debug(
            "[AUTH] get_current_user: resolved from session (user=%s)",
            session_user.get("preferred_username") or session_user.get("email") or session_user.get("id"),
        )
    else:
        logger.debug("[AUTH] get_current_user: no user in session or API token")
    if _deletion_fenced(request, session_user):
        return None
    if isinstance(session_user, dict):
        limited = _limit_admin_rights(session_user)
        if limited is not session_user:
            # Also for code that reads the session itself, and for sessions from before the switch.
            request.session["user"] = session_user = limited
    return session_user


def get_admin_user(request: Request) -> dict | None:
    """Return the current user when they are an administrator, otherwise ``None``.

    Admin checks must go through :func:`get_current_user` so that revoked or
    expired server-side sessions, and accounts being deleted, are rejected.
    Reading ``request.session["user"]`` directly would trust the signed cookie
    alone, which stays valid until it expires.
    """
    user = get_current_user(request)
    if isinstance(user, dict) and user.get("is_admin"):
        return user
    return None


def require_admin(request: Request) -> dict:
    """FastAPI dependency that returns the admin user or raises HTTP 403."""
    user = get_admin_user(request)
    if user is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user


def require_admin_when_auth_enabled(request: Request) -> None:
    """Allow only administrators, but keep installs without accounts working.

    Use this for routes that act on the operator's global credentials or on
    files of every account.  With ``AUTH_ENABLED=false`` there is one trusted
    user and no admin flag, so nothing is checked.
    """
    if settings.auth_enabled:
        require_admin(request)


def _resolve_bearer_user(request: Request, db: Session) -> dict | None:
    """Resolve a user from a Bearer API token in the Authorization header.

    If the header is present and the token is valid, updates usage tracking
    (last_used_at, last_used_ip) and returns a synthetic user dict compatible
    with the session user format.

    Returns:
        A user dict or ``None`` if no valid Bearer token is present.
    """
    auth_header = request.headers.get("authorization", "")
    if not isinstance(auth_header, str) or not auth_header.startswith("Bearer "):
        logger.debug("[AUTH] _resolve_bearer_user: no Bearer token in Authorization header")
        return None

    raw_token = auth_header[7:]
    if not raw_token or not isinstance(raw_token, str):
        logger.debug("[AUTH] _resolve_bearer_user: empty or invalid token after 'Bearer ' prefix")
        return None

    from app.api.api_tokens import hash_token
    from app.models import ApiToken

    token_hash = hash_token(raw_token)
    db_token = db.query(ApiToken).filter(ApiToken.token_hash == token_hash, ApiToken.is_active.is_(True)).first()
    if db_token is None:
        logger.debug("[AUTH] _resolve_bearer_user: no active API token matched the provided hash")
        return None

    # Reject tokens that have passed their optional expiry.
    if db_token.expires_at is not None:
        now_utc = datetime.now(timezone.utc)
        expires_aware = db_token.expires_at
        if expires_aware.tzinfo is None:
            expires_aware = expires_aware.replace(tzinfo=timezone.utc)
        if now_utc > expires_aware:
            logger.debug("[AUTH] _resolve_bearer_user: API token id=%s has expired", db_token.id)
            return None

    logger.debug(
        "[AUTH] _resolve_bearer_user: matched API token id=%s owner=%s",
        db_token.id,
        db_token.owner_id,
    )

    if _deletion_fenced(request, {"id": db_token.owner_id}, db=db):
        return None

    # Scopes (#1580): a token without "*" may only call the routes its scopes allow (403 otherwise).
    from app.utils.token_scopes import check_request, parse_scopes

    scopes = parse_scopes(getattr(db_token, "scopes", None))
    check_request(scopes, request)

    # Update usage tracking
    try:
        db_token.last_used_at = datetime.now(timezone.utc)
        # Extract client IP (respect X-Forwarded-For from reverse proxy)
        client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if not client_ip and request.client:
            client_ip = request.client.host
        db_token.last_used_ip = client_ip or None
        db.commit()
    except Exception:
        db.rollback()
        logger.debug("Failed to update API token usage tracking for token_id=%s", db_token.id)

    # Build a synthetic user dict that mimics the session user format
    return {
        "id": db_token.owner_id,
        "email": db_token.owner_id,
        "preferred_username": db_token.owner_id,
        "is_admin": False,
        "_api_token_id": db_token.id,
        "_api_token_scopes": scopes,
    }


def get_current_user_id(request: Request) -> str:
    """Return a stable string identifier for the authenticated user.

    Falls back to ``"anonymous"`` when no user is in the session (e.g. when
    AUTH_ENABLED=False in single-user mode).  The returned value is consistent
    with how pipeline and file ownership is stored in the database.

    Priority order: ``preferred_username`` → ``email`` → ``id`` → ``"anonymous"``.

    Args:
        request: The current FastAPI request.

    Returns:
        A non-empty string identifying the current user.
    """
    user = get_current_user(request)
    if not user or not isinstance(user, dict):
        return "anonymous"
    return user.get("preferred_username") or user.get("email") or user.get("id") or "anonymous"


def require_login(func):
    if not AUTH_ENABLED:
        return func  # no-op

    async def call(request: Request, args: tuple, kwargs: dict):
        """Run the route. A plain ``def`` goes to a worker thread, or its database queries would stop every request."""
        if inspect.iscoroutinefunction(func):
            return await func(*args, request=request, **kwargs)
        return await run_in_threadpool(func, *args, request=request, **kwargs)

    def bearer_user(request: Request) -> dict | None:
        from app.database import SessionLocal

        db = SessionLocal()
        try:
            return _resolve_bearer_user(request, db)
        finally:
            db.close()

    @wraps(func)
    async def wrapper(request: Request, *args, **kwargs):
        url_path = urlparse(str(request.url)).path
        # Check session auth first
        # Session cookies are signed but intentionally not authoritative: the
        # server-side record is revocable and must be checked on every request.
        if request.session.get("user") and await run_in_threadpool(get_current_user, request):
            logger.debug("[AUTH] require_login: session auth OK for %s", url_path)
            if _needs_provider_for_admin(request, url_path):
                request.session["redirect_after_login"] = str(request.url)
                return RedirectResponse(url="/oauth-login", status_code=status.HTTP_302_FOUND)
            return await call(request, args, kwargs)

        # Fall back to Bearer token auth for API endpoints
        if url_path.startswith("/api/"):
            logger.debug("[AUTH] require_login: no session, trying Bearer token for %s", url_path)
            try:
                api_user = await run_in_threadpool(bearer_user, request)
            except TokenScopeDenied as exc:
                return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
            except Exception:
                api_user = None

            if api_user:
                request.state.api_token_user = api_user
                logger.debug(
                    "[AUTH] require_login: Bearer token auth OK for %s (user=%s)", url_path, api_user.get("id")
                )
                return await call(request, args, kwargs)

            logger.debug("[AUTH] require_login: no valid auth for API endpoint %s — returning 401", url_path)
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"error": "Not authenticated"},
            )

        # Non-API endpoint with no session — redirect to login
        logger.debug("[AUTH] require_login: no session for %s — redirecting to /login", url_path)
        request.session["redirect_after_login"] = str(request.url)
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    return wrapper


# At home nothing about the people in the house goes to another server, not even a hash of their address.
LOCAL_AVATAR = "/static/images/default-avatar.svg"


def get_gravatar_url(email: str) -> str:
    """Return the picture address for *email*: Gravatar, or a local picture at home."""
    email = email.lower().strip()
    if home_mode():
        return LOCAL_AVATAR
    # SHA256 is recommended by Gravatar
    email_hash = hashlib.sha256(email.encode("utf-8")).hexdigest()
    return f"https://www.gravatar.com/avatar/{email_hash}?d=identicon"


def _first_password_file() -> str | None:
    """Return where the generated first password is stored, while it still works.

    The lite image generates the password and names the file. The path is shown on the sign-in page, never
    the password. As soon as a database admin exists the bootstrap login is off, and so is the hint.
    """
    path = os.environ.get("DOCUELEVATE_ADMIN_PASSWORD_FILE")
    if not path or not home_mode():
        return None
    if settings.multi_user_enabled:
        from app.database import SessionLocal

        try:
            with SessionLocal() as db:
                if (
                    db.query(_LocalUser.id)
                    .filter(_LocalUser.is_admin.is_(True), _LocalUser.is_active.is_(True))
                    .first()
                ):
                    return None
        except SQLAlchemyError:
            logger.warning("[AUTH] Could not check for local admins; hiding the first sign-in hint")
            return None
    return path


def _app_code_login(request: Request) -> bool:
    """Return whether the sign-in page was opened by the app and this instance sends app codes."""
    from app.services.app_welcome import is_offered

    return bool(request.session.get("mobile_redirect_uri")) and is_offered()


async def login(request: Request):
    """Show login page with appropriate authentication options."""
    # Persist the mobile deep-link redirect URI in the session so it survives
    # the OAuth provider round-trip and is available when auth completes.
    # Accepted schemes:
    #   • "docuelevate://" — production / EAS builds (custom app scheme)
    #   • "exp://"         — Expo Go development client
    # Only custom (non-HTTP) schemes are accepted to prevent open-redirect abuse.
    _MOBILE_ALLOWED_SCHEMES = ("docuelevate://", "exp://")
    if request.query_params.get("mobile") == "1":
        redirect_uri = request.query_params.get("redirect_uri", "")
        logger.debug(
            "[MOBILE] Login page opened with mobile=1: redirect_uri=%r client_ip=%s",
            redirect_uri,
            get_client_ip(request),
        )
        if any(redirect_uri.startswith(s) for s in _MOBILE_ALLOWED_SCHEMES):
            request.session["mobile_redirect_uri"] = redirect_uri
            logger.info(
                "[MOBILE] Mobile redirect URI stored in session: %r",
                redirect_uri,
            )
        else:
            logger.warning(
                "[MOBILE] Rejected redirect_uri with disallowed scheme: %r (allowed: %s)",
                redirect_uri,
                ", ".join(_MOBILE_ALLOWED_SCHEMES),
            )
    else:
        logger.debug(
            "[MOBILE] Login page opened without mobile=1 (standard browser flow) client_ip=%s",
            get_client_ip(request),
        )

    current_locale = detect_language(request)
    error = request.query_params.get("error")
    if request.query_params.get("error_key") in LOGIN_ERROR_KEYS:
        error = _translate(str(request.query_params["error_key"]), current_locale)
    elif error in _LOGIN_ERROR_TEXTS:
        error = _translate(_LOGIN_ERROR_TEXTS[error], current_locale)
    message = request.query_params.get("message")
    message_key = request.query_params.get("message_key")
    if message_key in {"auth.account_created_success"}:
        message = _translate(message_key, current_locale)
    if message == "You have been logged out successfully":
        message = _translate("auth.logout_success", current_locale)
    show_oauth = OAUTH_CONFIGURED

    # SSO Auto Login: redirect directly to SSO provider if configured. Invited members need the page for their code.
    app_code_login = _app_code_login(request)
    if not app_code_login and show_oauth and settings.sso_auto_login is True and not error and not message:
        return RedirectResponse(url="/oauth-login", status_code=status.HTTP_302_FOUND)

    from app.services import passkeys
    from app.utils.ui_interface import way_to_new
    from app.views.base import render_next_page  # imports this module

    context = {
        "error": error,
        "ui_to_new": way_to_new(request),
        "passkey_login": passkeys.available(request),
        "message": message,
        "show_oauth": show_oauth,
        "oauth_provider_name": OAUTH_PROVIDER_NAME,
        "social_providers": SOCIAL_PROVIDERS,
        "app_version": settings.version,
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "current_locale": current_locale,
        "_": lambda key, **kwargs: _translate(key, current_locale, **kwargs),
        # "Create account" link is only shown when multi-user mode AND local signup are both enabled
        "allow_signup": settings.multi_user_enabled and settings.allow_local_signup,
        # Invited members sign the app in with a code from their mail (#1595)
        "app_code_login": app_code_login,
        "home_mode": home_mode(),
        "legal_pages": legal_pages_enabled(),
        "first_password_file": _first_password_file(),
        "first_username": settings.admin_username,
    }
    page = render_next_page(request, "sign_in.html", lambda: context)
    return page or templates.TemplateResponse(request, "login.html", context=context)


async def oauth_login(request: Request):
    """Handle OAuth login flow"""
    if not OAUTH_CONFIGURED:
        logger.debug("[AUTH] oauth_login: OAuth not configured — redirecting to /login")
        return RedirectResponse(url="/login?error=OAuth+not+configured", status_code=status.HTTP_302_FOUND)

    redirect_uri = request.url_for("oauth_callback")
    logger.debug(
        "[AUTH] oauth_login: initiating Authentik OAuth redirect_uri=%s session_keys=%s",
        redirect_uri,
        list(request.session.keys()),
    )
    return await oauth.authentik.authorize_redirect(request, redirect_uri)


async def social_login(request: Request, provider: str):
    """Initiate a social login flow for the given provider.

    Args:
        request: The current FastAPI request.
        provider: One of the registered social provider keys (google, microsoft, apple, dropbox).

    Returns:
        A redirect to the provider's authorization page, or back to /login on error.
    """
    if provider not in SOCIAL_PROVIDERS:
        logger.debug(
            "[AUTH] social_login: unknown provider=%r (registered=%s)", provider, list(SOCIAL_PROVIDERS.keys())
        )
        return RedirectResponse(url="/login?error=Unknown+social+provider", status_code=status.HTTP_302_FOUND)

    # The app shares the cookies of the browser. Without the account list, Google would silently pick the account that
    # was used last, and nobody could change to another one after signing out of the app.
    from_app = bool(request.session.get("mobile_redirect_uri"))
    response = await start_social_login(request, provider, choose_account=from_app)
    if response is None:
        logger.debug("[AUTH] social_login: provider=%r registered but OAuth client not configured", provider)
        return RedirectResponse(url="/login?error=Provider+not+configured", status_code=status.HTTP_302_FOUND)
    return response


async def start_social_login(request: Request, provider: str, *, choose_account: bool = False):
    """Return the redirect to the provider's authorization page, or ``None`` when its client is not configured.

    Args:
        request: The current FastAPI request.
        provider: One of the registered social provider keys.
        choose_account: Ask Google and Microsoft to show their account list instead of taking the current account.
    """
    redirect_uri = request.url_for("social_callback", provider=provider)
    oauth_client = getattr(oauth, provider, None)
    if oauth_client is None:
        return None
    logger.debug(
        "[AUTH] start_social_login: initiating %s OAuth, redirect_uri=%s session_keys=%s",
        provider,
        redirect_uri,
        list(request.session.keys()),
    )
    extra = {"prompt": "select_account"} if choose_account and provider in ("google", "microsoft") else {}
    return await oauth_client.authorize_redirect(request, redirect_uri, **extra)


def _normalize_social_userinfo(provider: str, token: dict, raw_userinfo: dict | None) -> dict:
    """Normalize the userinfo payload from different social providers into a common format.

    Returns a dict with keys: sub, email, name, preferred_username, picture.

    Args:
        provider: The social provider key (google, microsoft, apple, dropbox).
        token: The OAuth token response from the provider. Included for future
            provider-specific claim extraction (e.g. ``id_token`` claims).
        raw_userinfo: The raw userinfo dict (may be None for providers without standard OIDC userinfo).

    Returns:
        A normalized user-data dict compatible with the session user format.
    """
    userinfo: dict = raw_userinfo or {}

    if provider == "dropbox":
        # Dropbox returns a non-standard userinfo response
        email = userinfo.get("email", "")
        name_info = userinfo.get("name", {})
        display_name = name_info.get("display_name", "") if isinstance(name_info, dict) else str(name_info)
        return {
            "sub": userinfo.get("account_id", email),
            "email": email,
            "name": display_name,
            "preferred_username": email,
            "picture": userinfo.get("profile_photo_url", ""),
        }

    if provider == "github":
        # GitHub returns login, id, name, email, avatar_url
        email = userinfo.get("email", "")
        return {
            "sub": str(userinfo.get("id", "")),
            "email": email,
            "name": userinfo.get("name", "") or userinfo.get("login", ""),
            "preferred_username": userinfo.get("login", email),
            "picture": userinfo.get("avatar_url", ""),
        }

    # Standard OIDC providers (Google, Microsoft, Apple)
    return {
        "sub": userinfo.get("sub", ""),
        "email": userinfo.get("email", ""),
        "name": userinfo.get("name", ""),
        "preferred_username": userinfo.get("email", ""),
        "picture": userinfo.get("picture", ""),
    }


async def apple_callback_post(code: str = Form(""), state: str = Form(""), error: str = Form("")) -> RedirectResponse:
    """Take Apple's answer, which arrives as a cross-site POST, and continue with the normal callback.

    Browsers do not send our session cookie with that POST, so the state could not be checked here. The redirect is a
    normal navigation that carries the cookie. This handler never touches the session.
    """
    values = {"code": code, "state": state, "error": error}
    query = urlencode({key: value for key, value in values.items() if value})
    return RedirectResponse(url=f"/social-callback/apple?{query}", status_code=status.HTTP_303_SEE_OTHER)


def _store_apple_grant(db: Session, owner: str | None, token: dict) -> None:
    """Keep Apple's refresh grant encrypted so that account deletion can revoke it. Raises without a usable grant."""
    from app.models import ProviderGrant
    from app.utils.encryption import encrypt_value

    grant_token = token.get("refresh_token")
    grant = db.query(ProviderGrant).filter_by(owner_id=owner, provider="apple").first()
    if grant_token:
        encrypted = encrypt_value(grant_token)
        if not encrypted or not encrypted.startswith("enc:"):
            raise RuntimeError("Apple grant encryption unavailable")
        if not grant:
            db.add(ProviderGrant(owner_id=owner, provider="apple", encrypted_token=encrypted))
        else:
            grant.encrypted_token = encrypted
        db.commit()
    elif not grant:
        raise RuntimeError("Apple did not provide a revocable grant")


def _finish_linking(
    request: Request, db: Session, provider: str, pending: dict, subject: str, token: dict
) -> RedirectResponse:
    """Connect the provider sign-in to the account that asked for it. Never signs anybody in."""
    from app.utils.user_scope import _owner_id_from_user

    user = get_current_user(request)
    owner = _owner_id_from_user(user) if isinstance(user, dict) else None
    if not owner or owner != pending.get("owner") or not login_links.is_fresh(pending):
        return _signed_in_redirect(request, login_links.result_url("expired"))
    if login_links.is_emergency(user):
        return _signed_in_redirect(request, login_links.result_url("emergency"))
    if not subject:
        return _signed_in_redirect(request, login_links.result_url("failed"))
    result = login_links.refusal(db, owner, provider, subject)
    task = None
    if result is None:
        if provider == "apple":
            _store_apple_grant(db, owner, token)
        result = login_links.connect(db, user, owner, provider, subject, get_client_ip(request))
        if result == "connected":
            task = BackgroundTask(
                login_links.notify_changed,
                user,
                owner,
                SOCIAL_PROVIDERS[provider]["name"],
                connected=True,
                locale=detect_language(request),
            )
    return _signed_in_redirect(request, login_links.result_url(result), background=task)


def _signed_in_redirect(request: Request, url: str, background: BackgroundTask | None = None) -> RedirectResponse:
    """Go on to *url* and remember it, in case the browser sends the provider's answer a second time."""
    request.session["signed_in_target"] = url
    return RedirectResponse(url=url, status_code=status.HTTP_302_FOUND, background=background)


def _repeated_answer(request: Request, error: Exception) -> RedirectResponse | None:
    """Return where to go when the provider's answer was used already and the person is signed in, else ``None``.

    Browsers sometimes request the callback twice. The second request finds its state used up, which is no failure
    for somebody whose sign-in just worked. Nothing is taken from the repeated answer.
    """
    if not isinstance(error, MismatchingStateError) or not get_current_user(request):
        return None
    target = request.session.get("signed_in_target") or "/upload"
    return RedirectResponse(url=target, status_code=status.HTTP_302_FOUND)


async def social_callback(request: Request, provider: str, db: Session = Depends(get_db)):
    """Handle the OAuth callback from a social login provider.

    After the user authorizes with the social provider, this endpoint exchanges
    the authorization code for tokens, extracts user information, creates or
    updates the user profile, and establishes a session.

    Args:
        request: The current FastAPI request.
        provider: One of the registered social provider keys.
        db: Database session (injected).

    Returns:
        A redirect to the user's original destination or the upload page.
    """
    if provider not in SOCIAL_PROVIDERS:
        logger.debug("[AUTH] social_callback: unknown provider=%r", provider)
        return RedirectResponse(url="/login?error=Unknown+social+provider", status_code=status.HTTP_302_FOUND)

    oauth_client = getattr(oauth, provider, None)
    if oauth_client is None:
        logger.debug("[AUTH] social_callback: provider=%r not configured", provider)
        return RedirectResponse(url="/login?error=Provider+not+configured", status_code=status.HTTP_302_FOUND)

    linking = login_links.take_request(request, provider)
    try:
        logger.debug("[AUTH] social_callback: exchanging auth code for provider=%s", provider)
        if provider == "apple":
            # Apple has no fixed client secret; it is signed anew for every sign-in.
            oauth_client.client_secret = apple_client_secret()
        token = await oauth_client.authorize_access_token(request)

        # Try standard OIDC userinfo first, fall back to token-embedded userinfo
        raw_userinfo = token.get("userinfo")
        if not raw_userinfo:
            logger.debug("[AUTH] social_callback: no userinfo in token, fetching from userinfo endpoint")
            try:
                resp = await oauth_client.userinfo(token=token)
                raw_userinfo = resp if isinstance(resp, dict) else resp.json() if hasattr(resp, "json") else {}
            except Exception:
                logger.debug("[AUTH] social_callback: userinfo endpoint failed, using empty dict", exc_info=True)
                raw_userinfo = {}

        user_data = _normalize_social_userinfo(provider, token, raw_userinfo)
        logger.debug(
            "[AUTH] social_callback: normalized user_data email=%s sub=%s provider=%s",
            user_data.get("email"),
            user_data.get("sub"),
            provider,
        )

        if linking is not None:
            return _finish_linking(request, db, provider, linking, str(user_data.get("sub") or ""), token)

        if not user_data.get("email"):
            logger.debug("[AUTH] social_callback: no email in user_data — aborting")
            return RedirectResponse(
                url="/login?error=Could+not+retrieve+email+from+provider",
                status_code=status.HTTP_302_FOUND,
            )

        from app.services.account_lifecycle_lock import async_account_lifecycle_lock
        from app.utils.user_scope import _owner_id_from_user

        # A sign-in connected to a profile opens that profile from here on (#1593).
        connected = signed_in_as_profile(db, user_data, provider)
        user_data = connected if connected is not user_data else connect_login(request, db, user_data, provider)

        async with async_account_lifecycle_lock(db, _owner_id_from_user(user_data)):
            # A new OAuth callback must not recreate a profile or provider grant
            # for an account already fenced by deletion.
            if _deletion_fenced(request, user_data, db=db):
                return RedirectResponse(url="/login?error=Account+unavailable", status_code=status.HTTP_302_FOUND)

            from app.utils.signup import social_refusal

            refusal = social_refusal(request, db, user_data, str(_owner_id_from_user(user_data) or ""))
            if refusal:
                return RedirectResponse(url=f"/login?error_key={refusal}", status_code=status.HTTP_302_FOUND)

            if provider == "apple":
                _store_apple_grant(db, _owner_id_from_user(user_data), token)

            # Add Gravatar if no picture provided
            if not user_data.get("picture") and user_data.get("email"):
                user_data["picture"] = get_gravatar_url(user_data["email"])

            # Tag the login source for audit/debugging
            user_data["auth_provider"] = provider

            # Social login users are never admin by default (admin must be granted
            # via the Authentik/OIDC admin group or manually in the admin panel)
            user_data["is_admin"] = False

            if _ensure_user_profile(db, user_data, is_admin=False) is True:
                note_new_sign_in(request, db, user_data)
            request.session["user"] = user_data

            # Create server-side session for tracking and revocation
            try:
                from app.utils.session_manager import create_session

                _session_user_id = (
                    user_data.get("sub")
                    or user_data.get("preferred_username")
                    or user_data.get("email")
                    or user_data.get("id")
                )
                if _session_user_id:
                    user_session = create_session(
                        db,
                        user_id=_session_user_id,
                        ip_address=get_client_ip(request),
                        user_agent=request.headers.get("user-agent"),
                    )
                    request.session["_session_token"] = user_session.session_token
            except Exception:
                db.rollback()
                logger.debug("[AUTH] Failed to create server-side session for social user", exc_info=True)

            provider_name = SOCIAL_PROVIDERS[provider]["name"]
            logger.info(
                "[SECURITY] SOCIAL_LOGIN_SUCCESS provider=%s user=%s", provider_name, user_data.get("email", "unknown")
            )
            # The address of a connected sign-in stays out of the audit log.
            account_name = user_data["preferred_username" if "login_email" in user_data else "email"]
            _record_login_event(db, request, account_name, success=True, method=f"social:{provider}")

            # Redirect first-time users to onboarding
            user_id = (
                user_data.get("sub")
                or user_data.get("preferred_username")
                or user_data.get("email")
                or user_data.get("id")
            )

            # Mobile app flow: issue an inline API token and redirect back to the app.
            logger.debug(
                "[MOBILE] social_callback: checking for mobile redirect (session has mobile_redirect_uri=%s)",
                "mobile_redirect_uri" in request.session,
            )
            finish_pending_invitation(request, db)
            mobile_resp = _create_mobile_redirect(request, db)
            if mobile_resp:
                logger.info("[MOBILE] social_callback: returning mobile redirect response for provider=%s", provider)
                return mobile_resp

            if user_id:
                profile = db.query(_UserProfile).filter(_UserProfile.user_id == user_id).first()
                if profile and not profile.onboarding_completed:
                    logger.debug("[AUTH] social_callback: user=%s needs onboarding, redirecting", user_id)
                    post_onboarding = request.session.pop("redirect_after_login", "/upload")
                    request.session["post_onboarding_redirect"] = post_onboarding
                    return _signed_in_redirect(request, "/onboarding")

            redirect_url = request.session.pop("redirect_after_login", "/upload")
            logger.debug("[AUTH] social_callback: login complete, redirecting to %s", redirect_url)
            return _signed_in_redirect(request, redirect_url)
    except Exception as e:
        if linking is not None:
            db.rollback()
            logger.warning("[SECURITY] LOGIN_CONNECT_FAILURE provider=%s error=%s", provider, type(e).__name__)
            done = login_links.recently_connected(db, str(linking.get("owner")), provider)
            return _signed_in_redirect(request, login_links.result_url("connected" if done else "failed"))
        repeated = _repeated_answer(request, e)
        if repeated:
            return repeated
        logger.warning("[SECURITY] SOCIAL_LOGIN_FAILURE provider=%s error=%s", provider, type(e).__name__)
        logger.debug("[AUTH] social_callback: full exception for provider=%s", provider, exc_info=True)
        return RedirectResponse(
            url="/login?error=Social+login+failed.+Please+try+again.", status_code=status.HTTP_302_FOUND
        )


def _ensure_user_profile(db: Session, user_data: dict, is_admin: bool = False) -> bool:
    """Create or update a UserProfile row for *user_data*.

    Uses the same identifier priority as ``get_current_owner_id`` (sub →
    preferred_username → email → id) so that the profile's ``user_id`` matches
    ``FileRecord.owner_id`` for every document the user uploads.

    For regular users, an existing profile is left unchanged so that
    admin-managed settings (tier, limits, etc.) are preserved across logins.

    For admin users (*is_admin=True*) the following rules apply:
    - If no profile exists: one is created with the highest subscription tier,
      ``is_complimentary=True``, and incomplete onboarding.  Administrative
      privileges do not replace the personal/Tribe and integration journey.
    - If a profile already exists: ``is_complimentary`` is set to ``True``
      and, when the current tier is ``"free"``, the tier is upgraded to the
      highest available plan.  Other admin-managed settings are left intact.

    Args:
        db: Active database session.
        user_data: Mapping of user attributes as returned by the OAuth provider
            or built by :func:`app.utils.local_auth.build_session_user`.
        is_admin: When ``True``, apply admin-specific defaults on first login
            and ensure the complimentary flag is always set.

    Returns:
        Whether a new account was created for somebody who is no admin.
    """
    from app.models import UserProfile
    from app.utils.subscription import TIER_ORDER

    highest_tier = TIER_ORDER[-1]

    user_id = (
        user_data.get("sub") or user_data.get("preferred_username") or user_data.get("email") or user_data.get("id")
    )
    if not user_id:
        logger.warning("Cannot create UserProfile: no stable user identifier in OAuth userinfo")
        return False

    # This check must propagate failures so callers never create a session or
    # mobile token when the fence cannot be verified.
    from app.services.account_deletion import assert_account_active

    assert_account_active(db, user_id)
    try:
        existing = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        if existing is None:
            display_name = user_data.get("name") or user_data.get("preferred_username") or user_data.get("email")
            email = user_data.get("email")
            profile = UserProfile(
                user_id=user_id,
                display_name=display_name,
                subscription_tier=highest_tier if is_admin else "free",
                is_complimentary=is_admin,
                onboarding_completed=False,
            )
            db.add(profile)
            db.commit()
            logger.info(
                "Auto-created UserProfile for user_id=%s (admin=%s, tier=%s)",
                user_id,
                is_admin,
                highest_tier if is_admin else "free",
            )
            # Notify admins and fire webhook for new (non-admin) user signup
            if not is_admin:
                welcome_new_account(db, str(user_id), display_name, email)
                return True
        elif is_admin:
            # Ensure existing admin profiles always have complimentary flag set.
            # Also upgrade from free tier to highest if still on default.
            changed = False
            if not existing.is_complimentary:
                existing.is_complimentary = True
                changed = True
            if (existing.subscription_tier or "free") == "free":
                existing.subscription_tier = highest_tier
                changed = True
            if changed:
                db.commit()
                logger.info(
                    "Updated admin UserProfile for user_id=%s (complimentary=True, tier=%s)",
                    user_id,
                    existing.subscription_tier,
                )
    except Exception:
        db.rollback()
        logger.exception("Failed to auto-create/update UserProfile for user_id=%s", user_id)
    return False


def welcome_new_account(
    db: Session, user_id: str, display_name: str | None, email: str | None, *, trial: bool = True
) -> None:
    """Start the trial of an account that is new and tell the operator about it. Never raises.

    Args:
        db: Active database session.
        user_id: Owner id of the account.
        display_name: Name for the operator's note.
        email: Address for the operator's note.
        trial: ``False`` for somebody who joins a Tribe that has its own package.
    """
    if trial:
        _start_solo_package(db, user_id)
    try:
        from app.utils.notification import notify_user_signup
        from app.utils.webhook import dispatch_webhook_event

        notify_user_signup(user_id, display_name=display_name, email=email)
        dispatch_webhook_event("user.signup", {"user_id": user_id, "display_name": display_name, "email": email})
    except Exception:
        logger.exception("Failed to send signup notification/webhook for user_id=%s", user_id)


def _start_solo_package(db: Session, user_id: str) -> None:
    """Start the trial of a new account (#1503). Never raises, so it cannot break a sign-up."""
    from app.utils.tribe_subscriptions import start_solo

    try:
        if start_solo(db, user_id) is not None:
            db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not start the package of a new account")


async def oauth_callback(request: Request, db: Session = Depends(get_db)):
    """Handle OAuth callback from provider"""
    try:
        logger.debug("[AUTH] oauth_callback: exchanging authorization code for token")
        token = await oauth.authentik.authorize_access_token(request)
        userinfo = token.get("userinfo")
        if not userinfo:
            logger.debug("[AUTH] oauth_callback: no userinfo in token response — aborting")
            return RedirectResponse(
                url="/login?error=Failed+to+retrieve+user+information", status_code=status.HTTP_302_FOUND
            )

        # Store user info in session
        user_data = dict(userinfo)
        logger.debug(
            "[AUTH] oauth_callback: received userinfo email=%s sub=%s groups=%s",
            user_data.get("email"),
            user_data.get("sub"),
            user_data.get("groups", []),
        )

        from app.services.account_lifecycle_lock import async_account_lifecycle_lock
        from app.utils.user_scope import _owner_id_from_user

        async with async_account_lifecycle_lock(db, _owner_id_from_user(user_data)):
            # Add Gravatar picture if no picture is provided
            if not user_data.get("picture") and user_data.get("email"):
                user_data["picture"] = get_gravatar_url(user_data["email"])

            # Check if user is admin based on OAuth groups or specific email
            # You can customize this logic based on your OAuth provider's attributes
            # For example, check if user has an "admin" group or specific email domain
            is_admin = False
            if "groups" in user_data:
                # Check if user is in admin group
                groups = user_data.get("groups", [])
                admin_group = (settings.admin_group_name or "admin").strip().lower()
                is_admin = admin_group in [group.lower() for group in groups]
                logger.debug(
                    "[AUTH] oauth_callback: admin group check — looking for %r in %s → is_admin=%s",
                    admin_group,
                    [g.lower() for g in groups],
                    is_admin,
                )

            # Set is_admin flag (defaults to False for OAuth users unless they're in admin group)
            user_data["is_admin"] = is_admin
            user_data["auth_method"] = "oidc"

            if _ensure_user_profile(db, user_data, is_admin=is_admin) is True:
                note_new_sign_in(request, db, user_data)
            request.session["user"] = user_data

            # Create server-side session for tracking and revocation
            try:
                from app.utils.session_manager import create_session

                _session_user_id = (
                    user_data.get("sub")
                    or user_data.get("preferred_username")
                    or user_data.get("email")
                    or user_data.get("id")
                )
                if _session_user_id:
                    user_session = create_session(
                        db,
                        user_id=_session_user_id,
                        ip_address=get_client_ip(request),
                        user_agent=request.headers.get("user-agent"),
                    )
                    request.session["_session_token"] = user_session.session_token
            except Exception:
                db.rollback()
                logger.debug("[AUTH] Failed to create server-side session for OAuth user", exc_info=True)

            # Log the successful authentication
            logger.info("[SECURITY] OAUTH_LOGIN_SUCCESS user=%s admin=%s", user_data.get("email", "unknown"), is_admin)
            _record_login_event(
                db,
                request,
                user_data.get("email") or user_data.get("preferred_username") or "unknown",
                success=True,
                method="oauth",
            )

            # Redirect first-time users to onboarding
            user_id = (
                user_data.get("sub")
                or user_data.get("preferred_username")
                or user_data.get("email")
                or user_data.get("id")
            )

            # Mobile app flow: issue an inline API token and redirect back to the app.
            # This check runs before onboarding so native-app users are never sent
            # to the web-based onboarding wizard.
            logger.debug(
                "[MOBILE] oauth_callback: checking for mobile redirect (session has mobile_redirect_uri=%s)",
                "mobile_redirect_uri" in request.session,
            )
            finish_pending_invitation(request, db)
            mobile_resp = _create_mobile_redirect(request, db)
            if mobile_resp:
                logger.info("[MOBILE] oauth_callback: returning mobile redirect response")
                return mobile_resp

            if user_id:
                profile = db.query(_UserProfile).filter(_UserProfile.user_id == user_id).first()
                if profile and not profile.onboarding_completed:
                    logger.debug("[AUTH] oauth_callback: user=%s needs onboarding, redirecting", user_id)
                    post_onboarding = request.session.pop("redirect_after_login", "/upload")
                    request.session["post_onboarding_redirect"] = post_onboarding
                    return _signed_in_redirect(request, "/onboarding")

            # Redirect to original destination or default
            redirect_url = request.session.pop("redirect_after_login", "/upload")
            logger.debug("[AUTH] oauth_callback: login complete, redirecting to %s", redirect_url)
            return _signed_in_redirect(request, redirect_url)
    except Exception as e:
        repeated = _repeated_answer(request, e)
        if repeated:
            return repeated
        logger.warning(f"[SECURITY] OAUTH_LOGIN_FAILURE error={type(e).__name__}")
        logger.debug("[AUTH] oauth_callback: full exception details", exc_info=True)
        return RedirectResponse(url=f"/login?error=Authentication+failed:+{str(e)}", status_code=status.HTTP_302_FOUND)


def _record_login_event(
    db: Session,
    request: Request,
    username: str,
    *,
    success: bool,
    method: str = "local",
    detail: str | None = None,
) -> None:
    """Write a login or login-failure audit event to the database.

    Failures are silently swallowed so that an audit-service error never
    prevents a legitimate login or surfaces an unrelated 500 error to the user.

    Args:
        db: Active database session.
        request: The current HTTP request (used to extract the client IP).
        username: The username that attempted authentication.
        success: ``True`` for a successful login, ``False`` for a failure.
        method: Authentication method, e.g. ``"local"`` or ``"oauth"``.
        detail: Optional extra context for failures (e.g. ``"wrong_password"``).
    """
    try:
        from app.utils.audit_service import record_event

        action = "login" if success else "login.failure"
        details: dict = {"method": method}
        if detail:
            details["reason"] = detail
        record_event(
            db,
            action=action,
            user=username,
            resource_type="session",
            ip_address=get_client_ip(request),
            details=details,
            severity="info" if success else "warning",
        )
    except Exception:
        db.rollback()
        logger.debug("Failed to write login audit event for user=%s", username, exc_info=True)

    from app.services.security_events import note_failed_login, note_login

    if success:
        note_login(db, request, request.session.get("user"), method)
    else:
        note_failed_login(db, request, username, method)


def _create_mobile_redirect(request: Request, db: Session) -> RedirectResponse | None:
    """Generate a mobile API token and return a redirect to the mobile app.

    If ``mobile_redirect_uri`` is stored in the session (set when the login
    page was opened with ``?mobile=1&redirect_uri=docuelevate://...``), this
    function creates a long-lived API token, appends it as a ``?token=``
    query parameter to the redirect URI, and returns the redirect so that
    ``WebBrowser.openAuthSessionAsync`` in the Expo app intercepts the
    deep link and stores the token.

    Returns ``None`` when the request is not part of a mobile SSO flow.

    Args:
        request: The current FastAPI request.  The ``user`` dict must already
            be stored in ``request.session`` before calling this function.
        db: Active database session used to persist the new API token.

    Returns:
        A ``RedirectResponse`` to the deep-link URI with ``?token=<plaintext>``,
        or ``None`` if no mobile redirect URI is pending.
    """
    mobile_redirect_uri = request.session.pop("mobile_redirect_uri", None)
    if not mobile_redirect_uri:
        logger.debug("[MOBILE] _create_mobile_redirect: no mobile_redirect_uri in session — skipping mobile flow")
        return None

    logger.info(
        "[MOBILE] _create_mobile_redirect: mobile flow detected, redirect_uri=%r",
        mobile_redirect_uri,
    )

    user = request.session.get("user") or {}
    owner_id = user.get("sub") or user.get("preferred_username") or user.get("email") or user.get("id")
    logger.debug(
        "[MOBILE] Resolving owner_id from session user: sub=%r preferred_username=%r email=%r id=%r → owner_id=%r",
        user.get("sub"),
        user.get("preferred_username"),
        user.get("email"),
        user.get("id"),
        owner_id,
    )
    if not owner_id:
        logger.warning("Mobile SSO redirect requested but no owner_id could be resolved from session")
        return None

    # Lazy imports to avoid circular dependency via app.api.__init__
    from app.api.api_tokens import generate_api_token, hash_token
    from app.models import ApiToken as _ApiToken

    plaintext = generate_api_token()
    token_hash_value = hash_token(plaintext)
    prefix = plaintext[:12]

    db_token = _ApiToken(
        owner_id=owner_id,
        name="Mobile App",
        token_hash=token_hash_value,
        token_prefix=prefix,
    )
    try:
        db.add(db_token)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to create mobile API token for owner_id=%s", owner_id)
        return None

    # Safely append the token as a query parameter, preserving any existing params.
    separator = "&" if "?" in mobile_redirect_uri else "?"
    redirect_url = f"{mobile_redirect_uri}{separator}{urlencode({'token': plaintext})}"

    # Never log the query string: it carries the plaintext API token.
    target = urlparse(mobile_redirect_uri)
    redirect_target = f"{target.scheme}://{target.netloc}{target.path}"
    logger.info(
        "[MOBILE] MOBILE_SSO_TOKEN_ISSUED owner=%s token_id=%s redirect_target=%s",
        owner_id,
        db_token.id,
        redirect_target,
    )
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_302_FOUND)


def _emergency_login(request: Request, db: Session, username: str, password: str) -> RedirectResponse | None:
    """Sign in with a one-time password from ``docuelevate emergency-login`` (#1827), or return ``None``."""
    from app.services import emergency_login

    user = emergency_login.claim(db, username, password)
    if user is None:
        return None
    ip_address = get_client_ip(request)
    try:
        token = emergency_login.open_session(db, user, ip_address, request.headers.get("user-agent"))
    except Exception:
        db.rollback()
        logger.exception("[SECURITY] Emergency sign-in could not be recorded and was refused")
        return RedirectResponse(url="/login?error=Account+unavailable", status_code=302)
    # Never hand out a long-lived app token for this sign-in.
    request.session.pop("mobile_redirect_uri", None)
    request.session["user"] = user
    request.session["_session_token"] = token
    return RedirectResponse(
        url=request.session.pop("redirect_after_login", "/upload"),
        status_code=302,
        background=BackgroundTask(emergency_login.notify_used, str(user["name"]), ip_address),
    )


async def finish_local_login(
    request: Request, db: Session, local_user: _LocalUser, method: str = "local"
) -> RedirectResponse:
    """Sign *local_user* in after every check has passed, and go on to where the person wanted to go.

    Args:
        request: The current request.
        db: Active database session.
        local_user: The active local account.
        method: How the person proved who they are, for the audit log.
    """
    user_data = _limit_admin_rights(_build_session_user(local_user))
    from app.services.account_lifecycle_lock import async_account_lifecycle_lock
    from app.utils.user_scope import _owner_id_from_user

    async with async_account_lifecycle_lock(db, _owner_id_from_user(user_data)):
        try:
            _ensure_user_profile(db, user_data, is_admin=bool(user_data.get("is_admin")))
        except Exception:
            logger.warning("Unable to verify account eligibility for local login", exc_info=True)
            return RedirectResponse(url="/login?error=Account+unavailable", status_code=302)
        request.session["user"] = user_data
        # Create server-side session for tracking and revocation
        try:
            from app.utils.session_manager import create_session

            user_session = create_session(
                db,
                user_id=local_user.email,
                ip_address=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
            request.session["_session_token"] = user_session.session_token
        except Exception:
            db.rollback()
            logger.debug("[AUTH] Failed to create server-side session", exc_info=True)
        logger.info("[SECURITY] LOCAL_LOGIN_SUCCESS user=%s method=%s", local_user.email, method)
        _record_login_event(db, request, local_user.email, success=True, method=method)

        # Mobile app flow: issue an inline API token and redirect back to the app.
        logger.debug(
            "[MOBILE] local auth: checking for mobile redirect (session has mobile_redirect_uri=%s)",
            "mobile_redirect_uri" in request.session,
        )
        finish_pending_invitation(request, db)
        mobile_resp = _create_mobile_redirect(request, db)
        if mobile_resp:
            logger.info("[MOBILE] local auth: returning mobile redirect response")
            return mobile_resp

        profile = db.query(_UserProfile).filter(_UserProfile.user_id == local_user.email).first()
        if profile and not profile.onboarding_completed:
            post_onboarding = request.session.pop("redirect_after_login", "/upload")
            request.session["post_onboarding_redirect"] = post_onboarding
            return RedirectResponse(url="/onboarding", status_code=302)
        redirect_url = request.session.pop("redirect_after_login", "/upload")
        return RedirectResponse(url=redirect_url, status_code=302)


async def auth(request: Request, db: Session = Depends(get_db)):
    """Handle local username/password authentication.

    In multi-user mode (``MULTI_USER_ENABLED=True``) local registered users are
    checked first; if no matching LocalUser is found the request falls through to
    the single admin-credential check so that single-user deployments continue to
    work without any database involvement.

    In single-user mode (``MULTI_USER_ENABLED=False``, the default) the LocalUser
    table is never queried — only the configured ADMIN_USERNAME / ADMIN_PASSWORD
    are accepted, preserving full backward compatibility.
    """
    if check_auth_rate_limit(request) is not None:
        return RedirectResponse(url="/login?error=Too+many+login+attempts.+Please+wait+a+minute.", status_code=302)

    form_data = await request.form()
    username = form_data.get("username")
    password = form_data.get("password")

    logger.debug(
        "[AUTH] Login attempt: username=%r password_provided=%s multi_user_enabled=%s",
        username,
        bool(password),
        settings.multi_user_enabled,
    )

    emergency = _emergency_login(request, db, str(username or ""), str(password or ""))
    if emergency is not None:
        return emergency

    # --- LocalUser check (multi-user mode only) ---
    if settings.multi_user_enabled:
        if not username:
            logger.warning(
                "[AUTH] LOGIN_FAILURE reason=empty_username multi_user_enabled=%s form_keys=%s content_type=%s",
                settings.multi_user_enabled,
                list(form_data.keys()),
                request.headers.get("content-type", "<missing>"),
            )
            return RedirectResponse(url="/login?error=Invalid+username+or+password", status_code=302)

        username_lower = username.lower()
        local_user = (
            db.query(_LocalUser)
            .filter(
                (func.lower(_LocalUser.username) == username_lower) | (func.lower(_LocalUser.email) == username_lower)
            )
            .first()
        )
        logger.debug(
            "[AUTH] LocalUser lookup: username=%r found=%s",
            username,
            local_user is not None,
        )
        if local_user is not None:
            if not local_user.is_active:
                logger.warning(
                    "[SECURITY] LOCAL_LOGIN_UNVERIFIED user=%s is_active=%s",
                    username,
                    local_user.is_active,
                )
                _record_login_event(db, request, username, success=False, detail="account_not_verified")
                return RedirectResponse(
                    url="/login?error=Please+verify+your+email+address+before+logging+in",
                    status_code=302,
                )
            pw_ok = _verify_password(password or "", local_user.hashed_password)
            logger.debug(
                "[AUTH] Password verification: user=%s ok=%s",
                username,
                pw_ok,
            )
            if not pw_ok:
                logger.warning("[SECURITY] LOCAL_LOGIN_FAILURE reason=wrong_password user=%s", username)
                _record_login_event(db, request, username, success=False, detail="wrong_password")
                return RedirectResponse(url="/login?error=Invalid+username+or+password", status_code=302)
            if second_factor.is_on(db, int(local_user.id)):
                # The password was right, but nobody is signed in before the second step (#1710).
                request.session[SECOND_FACTOR_KEY] = login_tickets.issue(
                    db, login_tickets.SECOND_FACTOR, int(local_user.id)
                )
                return RedirectResponse(url=SECOND_FACTOR_PATH, status_code=302)
            return await finish_local_login(request, db, local_user)

        # Local user not found; fall through to admin credential check below.
        logger.debug(
            "[AUTH] No LocalUser matched username=%r; falling through to admin credential check",
            username,
        )

    # --- Admin credentials (always available as a fallback / single-user mode) ---
    # Guard: only attempt the match when credentials are actually configured.
    # Without this guard, Python's `None == None` would be True when neither
    # ADMIN_USERNAME nor ADMIN_PASSWORD is set, allowing any request that omits
    # those form fields to be authenticated as an admin — creating a phantom
    # "None@local.docuelevate" admin profile with full privileges.
    local_admin_exists = False
    if settings.multi_user_enabled:
        local_admin_exists = (
            db.query(_LocalUser).filter(_LocalUser.is_admin.is_(True), _LocalUser.is_active.is_(True)).first()
            is not None
        )
    # Once database-backed local admins exist, the legacy global fallback must
    # be disabled so a placeholder ADMIN_PASSWORD cannot remain a backdoor.
    # This account exists only to administrate, so it is closed while that needs the provider.
    admin_configured = (
        bool(settings.admin_username and settings.admin_password)
        and not local_admin_exists
        and settings.admin_requires_sso is not True
    )
    logger.debug(
        "[AUTH] Admin credential check: admin_configured=%s username_match=%s multi_user_enabled=%s",
        admin_configured,
        (username or "").lower() == settings.admin_username.lower() if admin_configured else False,
        settings.multi_user_enabled,
    )
    if (
        admin_configured
        and settings.admin_username
        and settings.admin_password
        and (username or "").lower() == settings.admin_username.lower()
        and password == settings.admin_password
    ):
        admin_user_data = {
            "id": "admin",
            "name": "Administrator",
            "email": f"{username}@local.docuelevate",
            "preferred_username": username,
            "picture": "/static/images/default-avatar.svg",
            "is_admin": True,
        }
        from app.services.account_lifecycle_lock import async_account_lifecycle_lock
        from app.utils.user_scope import _owner_id_from_user

        async with async_account_lifecycle_lock(db, _owner_id_from_user(admin_user_data)):
            try:
                _ensure_user_profile(db, admin_user_data, is_admin=True)
            except Exception:
                logger.warning("Unable to verify account eligibility for admin login", exc_info=True)
                return RedirectResponse(url="/login?error=Account+unavailable", status_code=302)
            request.session["user"] = admin_user_data
            # Create server-side session for tracking and revocation
            try:
                from app.utils.session_manager import create_session

                admin_user_id = settings.admin_username or "admin"
                user_session = create_session(
                    db,
                    user_id=admin_user_id,
                    ip_address=get_client_ip(request),
                    user_agent=request.headers.get("user-agent"),
                )
                request.session["_session_token"] = user_session.session_token
            except Exception:
                db.rollback()
                logger.debug("[AUTH] Failed to create server-side session for admin", exc_info=True)
            logger.info("[SECURITY] LOCAL_LOGIN_SUCCESS user=%s", username)
            _record_login_event(db, request, username, success=True)

            # Mobile app flow: issue an inline API token and redirect back to the app.
            logger.debug(
                "[MOBILE] admin auth: checking for mobile redirect (session has mobile_redirect_uri=%s)",
                "mobile_redirect_uri" in request.session,
            )
            finish_pending_invitation(request, db)
            mobile_resp = _create_mobile_redirect(request, db)
            if mobile_resp:
                logger.info("[MOBILE] admin auth: returning mobile redirect response")
                return mobile_resp

            from app.services.bootstrap_admin import needs_own_admin_account

            profile = db.query(_UserProfile).filter(_UserProfile.user_id == username).first()
            if needs_own_admin_account(db, admin_user_data) or (profile and not profile.onboarding_completed):
                post_onboarding = request.session.pop("redirect_after_login", "/upload")
                request.session["post_onboarding_redirect"] = post_onboarding
                return RedirectResponse(url="/onboarding", status_code=302)

            redirect_url = request.session.pop("redirect_after_login", "/upload")
            return RedirectResponse(url=redirect_url, status_code=302)
    else:
        logger.warning(
            "[SECURITY] LOCAL_LOGIN_FAILURE reason=no_match user=%r "
            "multi_user_enabled=%s admin_configured=%s form_empty=%s",
            username,
            settings.multi_user_enabled,
            admin_configured,
            not username and not password,
        )
        _record_login_event(db, request, username or "anonymous", success=False, detail="invalid_credentials")
        return RedirectResponse(url="/login?error=Invalid+username+or+password", status_code=302)


async def logout(request: Request, db: Session = Depends(get_db)):
    """Handle user logout"""
    user = request.session.get("user")
    username = "unknown"
    if isinstance(user, dict):
        username = user.get("preferred_username") or user.get("email") or "unknown"
    logger.debug("[AUTH] logout: clearing session for user=%s client_ip=%s", username, get_client_ip(request))
    logger.info(f"[SECURITY] LOGOUT user={username}")
    try:
        from app.utils.audit_service import record_event

        record_event(
            db,
            action="logout",
            user=username,
            resource_type="session",
            ip_address=get_client_ip(request),
            severity="info",
        )
    except Exception:
        logger.debug("Failed to write logout audit event for user=%s", username, exc_info=True)
    # Revoke server-side session
    session_token = request.session.get("_session_token")
    if session_token:
        try:
            from app.utils.session_manager import validate_session

            user_session = validate_session(db, session_token)
            if user_session:
                user_session.is_revoked = True
                user_session.revoked_at = datetime.now(timezone.utc)
                db.commit()
        except Exception:
            logger.debug("[AUTH] Failed to revoke server-side session", exc_info=True)
    request.session.pop("_session_token", None)
    request.session.pop("user", None)
    return RedirectResponse(url="/login?message=You+have+been+logged+out+successfully", status_code=302)


if AUTH_ENABLED:
    router.add_api_route("/login", login, methods=["GET"])
    router.add_api_route("/oauth-login", oauth_login, methods=["GET"])
    router.add_api_route("/oauth-callback", oauth_callback, methods=["GET"])
    router.add_api_route("/social-login/{provider}", social_login, methods=["GET"])
    router.add_api_route("/social-callback/{provider}", social_callback, methods=["GET"])
    router.add_api_route("/social-callback/apple", apple_callback_post, methods=["POST"], include_in_schema=False)
    router.add_api_route("/auth", auth, methods=["POST"])
    router.add_api_route("/logout", logout, methods=["GET"])


@router.get("/api/auth/whoami")
@require_login
async def whoami(request: Request):
    """API endpoint to get current user information"""
    user = get_current_user(request)
    return user or {"error": "Not authenticated"}


@router.get("/private")
@require_login
async def private_page(request: Request):
    """A protected endpoint that requires login."""
    user = request.session.get("user")
    return {"message": "This is a protected page.", "user": user}
