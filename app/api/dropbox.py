"""
Dropbox API endpoints
"""

import logging
import os
import secrets
from typing import Annotated, Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_admin_when_auth_enabled, require_login
from app.config import settings
from app.database import get_db
from app.models import UserIntegration
from app.utils.borrowed_credentials import is_borrowed_for
from app.utils.oauth_helper import exchange_oauth_token
from app.utils.oauth_transactions import OAuthTransactionUnavailable, consume_pending_oauth, store_pending_oauth
from app.utils.settings_service import save_setting_to_db
from app.utils.settings_sync import notify_settings_updated
from app.utils.user_scope import get_current_owner_id

# Set up logging
logger = logging.getLogger(__name__)

router = APIRouter()

# With AUTH_ENABLED=false there is one trusted person without an id.
_LOCAL_OWNER = "local"


def _require_admin(request: Request) -> dict:
    """Ensure the caller is an admin. Raises 403 otherwise."""
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user


AdminUser = Annotated[dict, Depends(_require_admin)]


def _build_dropbox_redirect_uri(request: Request) -> str:
    """Build the Dropbox OAuth callback redirect URI.

    Uses ``PUBLIC_BASE_URL`` when configured (recommended for deployments behind
    a reverse proxy that doesn't forward ``X-Forwarded-Proto``).  Falls back to
    deriving the URI from the incoming request's scheme and host headers.
    """
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/") + "/dropbox-callback"
    return f"{request.url.scheme}://{request.url.netloc}/dropbox-callback"


def _owned_integration(db: Session, integration_id: int, owner_id: str) -> UserIntegration:
    """Return the caller's integration or raise 404."""
    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    return integration


def _operator_app_available() -> bool:
    """Whether people may sign in through the operator's Dropbox app."""
    return bool(
        settings.dropbox_allow_global_credentials_for_integrations
        and settings.dropbox_app_key
        and settings.dropbox_app_secret
    )


@router.post("/dropbox/auth-start")
@require_login
async def start_dropbox_oauth(
    request: Request,
    integration_id: Annotated[Optional[int], Form()] = None,
    app_key: Annotated[Optional[str], Form()] = None,
    app_secret: Annotated[Optional[str], Form()] = None,
    folder_path: Annotated[Optional[str], Form()] = None,
    db: Session = Depends(get_db),
):
    """Create a one-time, owner-bound Dropbox sign-in and return the address to open.

    The app secret stays in encrypted server-side storage until the callback.
    Without an ``integration_id`` the sign-in sets up the global connection,
    which only administrators may do.
    """
    owner_id = get_current_owner_id(request) or _LOCAL_OWNER
    use_operator_app = False
    if integration_id is not None:
        _owned_integration(db, integration_id, owner_id)
        if not app_key and not app_secret:
            if not _operator_app_available():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail="App Key and App Secret are required"
                )
            use_operator_app = True
            app_key, app_secret = settings.dropbox_app_key, settings.dropbox_app_secret
    else:
        require_admin_when_auth_enabled(request)
        app_key = app_key or settings.dropbox_app_key
        # A stored secret belongs to the stored key only.
        if not app_secret and app_key == settings.dropbox_app_key:
            app_secret = settings.dropbox_app_secret
    if not app_key or not app_secret:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="App Key and App Secret are required")

    state = secrets.token_urlsafe(32)
    redirect_uri = _build_dropbox_redirect_uri(request)
    transaction = {
        "integration_id": integration_id,
        "owner_id": owner_id,
        "app_key": app_key,
        # The operator's secret is read from the settings again, never copied.
        "app_secret": None if use_operator_app else app_secret,
        "use_operator_app": use_operator_app,
        "redirect_uri": redirect_uri,
        "folder_path": folder_path,
    }
    try:
        store_pending_oauth("Dropbox", state, transaction)
    except OAuthTransactionUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    request.session["dropbox_oauth"] = {"state": state, "owner_id": owner_id, "integration_id": integration_id}
    query = urlencode(
        {
            "client_id": app_key,
            "response_type": "code",
            "token_access_type": "offline",
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )
    return {"authorize_url": f"https://www.dropbox.com/oauth2/authorize?{query}"}


def _consume_dropbox_oauth(request: Request, state: str) -> dict:
    """Return the pending sign-in for *state*, or raise when it is not this caller's or was used before."""
    invalid = HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired Dropbox sign-in")
    started = request.session.get("dropbox_oauth") or {}
    owner_id = get_current_owner_id(request) or _LOCAL_OWNER
    if not started or not secrets.compare_digest(state.encode(), str(started.get("state", "")).encode()):
        raise invalid
    if owner_id != started.get("owner_id"):
        raise invalid
    try:
        pending = consume_pending_oauth("Dropbox", state)
    except OAuthTransactionUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    if (
        not pending
        or pending.get("owner_id") != owner_id
        or pending.get("integration_id") != started.get("integration_id")
    ):
        raise invalid
    return pending


@router.post("/dropbox/exchange-token")
@require_login
async def exchange_dropbox_token(
    request: Request,
    code: Annotated[str, Form(...)],
    state: Annotated[str, Form(...)],
    db: Session = Depends(get_db),
):
    """Finish a sign-in started with ``/dropbox/auth-start`` and save the credentials on the server.

    The answer never contains the refresh token or the app secret. For a personal
    integration it holds the short-lived access token the folder browser needs.
    """
    started = request.session.get("dropbox_oauth") or {}
    pending = _consume_dropbox_oauth(request, state)
    # Checked against the pending sign-in above. Taken from the session, because the pending data also
    # holds the app secret and these two values are logged.
    integration_id = started.get("integration_id")
    owner_id = get_current_owner_id(request) or _LOCAL_OWNER
    app_key, app_secret = pending.get("app_key"), pending.get("app_secret")
    if integration_id is not None:
        integration = _owned_integration(db, integration_id, owner_id)
        if is_borrowed_for(db, integration, owner_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This connection uses someone else's account. Ask a Tribe admin.",
            )
    else:
        require_admin_when_auth_enabled(request)
    if pending.get("use_operator_app"):
        if not _operator_app_available():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Global credentials for integrations are not enabled"
            )
        app_key, app_secret = settings.dropbox_app_key, settings.dropbox_app_secret

    token_data = exchange_oauth_token(
        provider_name="Dropbox",
        token_url="https://api.dropboxapi.com/oauth2/token",
        payload={
            "client_id": app_key,
            "client_secret": app_secret,
            "code": code,
            "redirect_uri": pending["redirect_uri"],
            "grant_type": "authorization_code",
        },
    )
    request.session.pop("dropbox_oauth", None)
    refresh_token = token_data["refresh_token"]

    if integration_id is not None:
        # Same path as a change in the dashboard, so follow-up work such as the Dropbox true-up still starts.
        from app.api.integrations import IntegrationUpdate, update_integration

        credentials = (
            {"refresh_token": refresh_token, "use_global_app_secret": True}
            if pending.get("use_operator_app")
            else {"refresh_token": refresh_token, "app_key": app_key, "app_secret": app_secret}
        )
        update_integration(integration.id, request, IntegrationUpdate(credentials=credentials), db, owner_id)
        return {"status": "success", "integration_id": integration.id, "access_token": token_data["access_token"]}

    values = {
        "dropbox_refresh_token": refresh_token,
        "dropbox_app_key": app_key,
        "dropbox_app_secret": app_secret,
        "dropbox_folder": pending.get("folder_path") or settings.dropbox_folder,
    }
    for key in ("dropbox_refresh_token", "dropbox_app_key", "dropbox_app_secret", "dropbox_folder"):
        value = values[key]
        if not value:
            continue
        if not save_setting_to_db(db, key, value, changed_by=owner_id):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to save Dropbox settings"
            )
        setattr(settings, key, value)
    notify_settings_updated()
    return {"status": "success", "integration_id": None}


@router.post("/dropbox/update-settings")
async def update_dropbox_settings(
    request: Request,
    refresh_token: Annotated[str, Form(...)],
    _admin: AdminUser,
    app_key: Annotated[Optional[str], Form()] = None,
    app_secret: Annotated[Optional[str], Form()] = None,
    folder_path: Annotated[Optional[str], Form()] = None,
    db: Session = Depends(get_db),
):
    """
    Update Dropbox settings in memory and persist to the database.
    """
    try:
        logger.info("Updating Dropbox settings in memory and database")

        user = request.session.get("user", {}) if hasattr(request, "session") else {}
        changed_by = (
            user.get("preferred_username") or user.get("username") or user.get("email") or user.get("id") or "wizard"
        )

        # Update settings in memory and persist to database
        if refresh_token:
            settings.dropbox_refresh_token = refresh_token
            save_setting_to_db(db, "dropbox_refresh_token", refresh_token, changed_by=changed_by)
            logger.info("Updated DROPBOX_REFRESH_TOKEN in memory and database")

        if app_key:
            settings.dropbox_app_key = app_key
            save_setting_to_db(db, "dropbox_app_key", app_key, changed_by=changed_by)
            logger.info("Updated DROPBOX_APP_KEY in memory and database")

        if app_secret:
            settings.dropbox_app_secret = app_secret
            save_setting_to_db(db, "dropbox_app_secret", app_secret, changed_by=changed_by)
            logger.info("Updated DROPBOX_APP_SECRET in memory and database")

        if folder_path:
            settings.dropbox_folder = folder_path
            save_setting_to_db(db, "dropbox_folder", folder_path, changed_by=changed_by)
            logger.info("Updated DROPBOX_FOLDER in memory and database")

        notify_settings_updated()

        return {
            "status": "success",
            "message": "Dropbox settings have been updated in memory and saved to database",
        }

    except Exception as e:
        logger.exception(f"Unexpected error updating Dropbox settings: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update Dropbox settings: {str(e)}",
        )


@router.get("/dropbox/test-token", dependencies=[Depends(require_admin_when_auth_enabled)])
@require_login
async def test_dropbox_token(request: Request):
    """
    Test if the configured Dropbox token is valid and return expiration information.
    """
    try:
        logger.info("Testing Dropbox token validity")

        if not settings.dropbox_refresh_token or not settings.dropbox_app_key or not settings.dropbox_app_secret:
            logger.warning("Dropbox credentials not fully configured")
            return {
                "status": "error",
                "message": "Dropbox credentials are not fully configured",
            }

        async with httpx.AsyncClient() as client:
            # Check token validity by getting current account info
            headers = {"Authorization": f"Bearer {settings.dropbox_refresh_token}"}
            response = await client.post(
                "https://api.dropboxapi.com/2/users/get_current_account",
                headers=headers,
                timeout=settings.http_request_timeout,
            )

            # If token is invalid, try refreshing it
            if response.status_code == 401:
                logger.info("Dropbox access token invalid or expired, trying to refresh")

                # Get a new access token using the refresh token
                refresh_url = "https://api.dropbox.com/oauth2/token"
                refresh_data = {
                    "grant_type": "refresh_token",
                    "refresh_token": settings.dropbox_refresh_token,
                    "client_id": settings.dropbox_app_key,
                    "client_secret": settings.dropbox_app_secret,
                }

                refresh_response = await client.post(
                    refresh_url, data=refresh_data, timeout=settings.http_request_timeout
                )

                if refresh_response.status_code != 200:
                    logger.error(f"Failed to refresh Dropbox token: {refresh_response.text}")
                    return {
                        "status": "error",
                        "message": "Refresh token has expired or is invalid",
                        "needs_reauth": True,
                    }

                token_info = refresh_response.json()
                access_token = token_info.get("access_token")

                # Try again with the new access token
                headers = {"Authorization": f"Bearer {access_token}"}
                response = await client.post(
                    "https://api.dropboxapi.com/2/users/get_current_account",
                    headers=headers,
                    timeout=settings.http_request_timeout,
                )

            if response.status_code != 200:
                logger.error(f"Dropbox token test failed: {response.status_code} {response.text}")
                return {
                    "status": "error",
                    "message": f"Token validation failed with status {response.status_code}: {response.text}",
                }

            # Get account info
            account_info = response.json()
        account_email = account_info.get("email", "Unknown account")
        account_name = account_info.get("name", {}).get("display_name", "Unknown user")

        # Dropbox refresh tokens don't expire, but we should note that in our response
        token_info = {
            "expires_in_human": "Never expires (perpetual token)",
            "is_perpetual": True,
        }

        logger.info(f"Successfully connected to Dropbox as {account_email}")

        return {
            "status": "success",
            "message": "Dropbox connection successful",
            "account": account_email,
            "account_name": account_name,
            "token_info": token_info,
        }

    except Exception as e:
        logger.exception(f"Unexpected error testing Dropbox token: {str(e)}")
        return {"status": "error", "message": f"Connection error: {str(e)}"}


@router.post("/dropbox/list-folders")
@require_login
async def list_dropbox_folders(
    request: Request,
    access_token: Annotated[str, Form(...)],
    path: Annotated[str, Form()] = "",
):
    """
    List folders in a Dropbox account for the directory selector.

    Accepts an OAuth access token (short-lived) and a path to list.
    Returns a flat list of folder entries under the given path.
    """
    try:
        # Normalize path: Dropbox API uses "" for root, otherwise "/path"
        folder_path = path.strip()
        if folder_path == "/":
            folder_path = ""
        elif folder_path and not folder_path.startswith("/"):
            folder_path = f"/{folder_path}"

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

        payload = {
            "path": folder_path,
            "recursive": False,
            "include_deleted": False,
            "include_has_explicit_shared_members": False,
            "include_mounted_folders": True,
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.dropboxapi.com/2/files/list_folder",
                headers=headers,
                json=payload,
                timeout=settings.http_request_timeout,
            )

        if response.status_code == 401:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Access token is invalid or expired. Please re-authorize.",
            )

        if response.status_code != 200:
            logger.error(f"Dropbox list_folder failed: {response.status_code} {response.text}")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to list Dropbox folders: {response.text}",
            )

        data = response.json()
        folders = []
        for entry in data.get("entries", []):
            if entry.get(".tag") == "folder":
                folders.append(
                    {
                        "name": entry["name"],
                        "path": entry["path_display"],
                        "id": entry.get("id", ""),
                    }
                )

        # Sort folders alphabetically
        folders.sort(key=lambda f: f["name"].lower())

        return {
            "folders": folders,
            "path": folder_path or "/",
            "has_more": data.get("has_more", False),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error listing Dropbox folders: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list folders: {str(e)}",
        )


@router.post("/dropbox/create-folder")
@require_login
async def create_dropbox_folder(
    request: Request,
    access_token: Annotated[str, Form(...)],
    parent_path: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
):
    """Create a Dropbox folder below the currently browsed parent path."""
    folder_name = name.strip()
    if not folder_name or folder_name in {".", ".."} or any(char in folder_name for char in ("/", "\\", "\x00")):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Folder name must not be empty or contain path separators",
        )

    parent = parent_path.strip().rstrip("/")
    if parent == "/":
        parent = ""
    elif parent and not parent.startswith("/"):
        parent = f"/{parent}"
    path = f"{parent}/{folder_name}"

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    payload = {"path": path, "autorename": False}

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.dropboxapi.com/2/files/create_folder_v2",
                headers=headers,
                json=payload,
                timeout=settings.http_request_timeout,
            )
        if response.status_code == 401:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Access token is invalid or expired. Please re-authorize.",
            )
        if response.status_code == 409:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A folder with this name already exists at the selected location",
            )
        if response.status_code != 200:
            logger.warning("Dropbox create_folder failed with status %s", response.status_code)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Dropbox could not create the folder",
            )

        metadata = response.json().get("metadata", {})
        return {
            "name": metadata.get("name", folder_name),
            "path": metadata.get("path_display", path),
            "id": metadata.get("id", ""),
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Error creating Dropbox folder: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create Dropbox folder",
        ) from exc


@router.post("/dropbox/save-settings")
async def save_dropbox_settings(
    request: Request,
    refresh_token: Annotated[str, Form(...)],
    _admin: AdminUser,
    db: Session = Depends(get_db),
    app_key: Annotated[Optional[str], Form()] = None,
    app_secret: Annotated[Optional[str], Form()] = None,
    folder_path: Annotated[Optional[str], Form()] = None,
):
    """
    Save Dropbox settings to database (primary) and .env file (best-effort).
    """
    try:
        user = request.session.get("user", {}) if hasattr(request, "session") else {}
        changed_by = (
            user.get("preferred_username") or user.get("username") or user.get("email") or user.get("id") or "wizard"
        )

        # Update settings in memory
        if refresh_token:
            settings.dropbox_refresh_token = refresh_token
        if app_key:
            settings.dropbox_app_key = app_key
        if app_secret:
            settings.dropbox_app_secret = app_secret
        if folder_path:
            settings.dropbox_folder = folder_path

        # Persist to database (primary storage)
        if refresh_token:
            save_setting_to_db(db, "dropbox_refresh_token", refresh_token, changed_by=changed_by)
        if app_key:
            save_setting_to_db(db, "dropbox_app_key", app_key, changed_by=changed_by)
        if app_secret:
            save_setting_to_db(db, "dropbox_app_secret", app_secret, changed_by=changed_by)
        if folder_path:
            save_setting_to_db(db, "dropbox_folder", folder_path, changed_by=changed_by)

        # Best-effort .env file write
        try:
            env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), ".env")
            if not os.path.exists(env_path):
                logger.warning(f".env file not found at {env_path}, skipping file write")
            else:
                logger.info(f"Updating Dropbox settings in {env_path}")

                with open(env_path, "r") as f:
                    env_lines = f.readlines()

                dropbox_settings = {"DROPBOX_REFRESH_TOKEN": refresh_token}
                if app_key:
                    dropbox_settings["DROPBOX_APP_KEY"] = app_key
                if app_secret:
                    dropbox_settings["DROPBOX_APP_SECRET"] = app_secret
                if folder_path:
                    dropbox_settings["DROPBOX_FOLDER"] = folder_path

                updated = set()
                new_env_lines = []
                for line in env_lines:
                    stripped_line = line.rstrip()
                    is_updated = False
                    for key, value in dropbox_settings.items():
                        if stripped_line.startswith(f"{key}=") or stripped_line.startswith(f"# {key}="):
                            new_env_lines.append(f"{key}={value}")
                            updated.add(key)
                            is_updated = True
                            break
                    if not is_updated:
                        new_env_lines.append(stripped_line)

                for key, value in dropbox_settings.items():
                    if key not in updated:
                        new_env_lines.append(f"{key}={value}")

                with open(env_path, "w") as f:
                    f.write("\n".join(new_env_lines) + "\n")

                logger.info("Successfully updated Dropbox settings in .env file")
        except Exception as env_err:
            logger.warning(f"Failed to write .env file (non-fatal): {env_err}")

        notify_settings_updated()

        logger.info("Successfully saved Dropbox settings")
        return {"status": "success", "message": "Dropbox settings have been saved"}

    except Exception as e:
        logger.exception(f"Unexpected error saving Dropbox settings: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to save Dropbox settings: {str(e)}",
        )
