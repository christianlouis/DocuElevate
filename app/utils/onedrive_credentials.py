"""Resolve OneDrive sign-ins of personal integrations and keep them renewable.

A personal integration stores only the person's own grant. When the operator's Microsoft app was used for the
sign-in, its client secret is read from the settings each time, so rotating it does not break any integration.
Records from before this rule still carry a copy of the client credentials and keep working.
"""

import json
import logging
from typing import Any

import requests
from sqlalchemy.orm import Session

from app.config import settings

logger = logging.getLogger(__name__)

GRAPH_SCOPE = "https://graph.microsoft.com/.default"


class OneDriveSignInError(ValueError):
    """The stored sign-in cannot be used. ``expired`` says whether signing in again helps."""

    def __init__(self, message: str, *, expired: bool = False) -> None:
        super().__init__(message)
        self.expired = expired


def resolve_onedrive_app(credentials: dict[str, Any]) -> tuple[str, str]:
    """Return ``(client_id, client_secret)`` of the Microsoft app this sign-in belongs to."""
    if credentials.get("use_global_app_secret"):
        client_id, client_secret = settings.onedrive_client_id, settings.onedrive_client_secret
    else:
        client_id, client_secret = credentials.get("client_id"), credentials.get("client_secret")
    if not client_id or not client_secret:
        raise OneDriveSignInError("OneDrive integration is missing client_id or client_secret in credentials")
    return str(client_id), str(client_secret)


def onedrive_tenant(config: dict[str, Any], credentials: dict[str, Any]) -> str:
    """Return the tenant the grant was issued in. A single-tenant app refuses the general ``common`` address."""
    return str(credentials.get("tenant_id") or config.get("tenant_id") or "common")


def renew_onedrive_access(
    config: dict[str, Any],
    credentials: dict[str, Any],
    *,
    integration_id: int | None = None,
    db: Session | None = None,
    timeout: float = 30,
) -> str:
    """Trade the stored refresh token for a short-lived access token and keep the renewed refresh token."""
    refresh_token = str(credentials.get("refresh_token") or "")
    if not refresh_token:
        raise OneDriveSignInError("OneDrive integration has no sign-in", expired=True)
    client_id, client_secret = resolve_onedrive_app(credentials)
    response = requests.post(
        f"https://login.microsoftonline.com/{onedrive_tenant(config, credentials)}/oauth2/v2.0/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": f"{GRAPH_SCOPE} offline_access",
        },
        timeout=timeout,
        allow_redirects=False,
    )
    if response.status_code in (400, 401, 403):
        try:
            code = str(response.json().get("error") or "")
        except (ValueError, AttributeError):
            code = ""
        raise OneDriveSignInError(
            "Microsoft refused the stored OneDrive sign-in",
            expired=code not in ("invalid_client", "unauthorized_client"),
        )
    response.raise_for_status()
    data = response.json()
    access_token = data.get("access_token")
    if not access_token:
        raise OneDriveSignInError("Microsoft returned no access token", expired=True)
    keep_renewed_token(integration_id, refresh_token, data.get("refresh_token"), db=db)
    return str(access_token)


def keep_renewed_token(
    integration_id: int | None, used_token: str, new_token: str | None, *, db: Session | None = None
) -> None:
    """Store the refresh token Microsoft handed out in exchange for *used_token*.

    A refresh token ends 90 days after it was issued, so an integration that never keeps the new one stops
    working after three months. A sign-in the person renewed in the meantime is left alone. Never raises.
    """
    if not integration_id or not new_token or new_token == used_token:
        return
    from app.database import SessionLocal
    from app.models import UserIntegration
    from app.utils.encryption import decrypt_value, encrypt_value

    session = db or SessionLocal()
    try:
        row = session.query(UserIntegration).filter(UserIntegration.id == integration_id).first()
        stored = json.loads(decrypt_value(row.credentials) or "{}") if row and row.credentials else {}
        if stored.get("refresh_token") != used_token:
            return
        stored["refresh_token"] = new_token
        row.credentials = encrypt_value(json.dumps(stored))
        session.commit()
    except Exception as exc:  # noqa: BLE001 - the access token in hand still works
        session.rollback()
        logger.warning("Could not keep the renewed OneDrive sign-in of integration %s: %s", integration_id, type(exc))
    finally:
        if db is None:
            session.close()
