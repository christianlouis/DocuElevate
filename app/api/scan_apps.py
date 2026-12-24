"""Connect scan apps and scanners to the signed-in account (#1737)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.auth import require_login
from app.config import settings
from app.middleware.scan_app_auth import PAPERLESS_ROOT, WEBDAV_ROOT
from app.models import ApiToken
from app.services import scan_apps
from app.services.scan_apps import DbSession
from app.utils.audit_service import record_change
from app.utils.times import as_utc
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/scan-apps", tags=["Scan apps"])


class ConnectionBody(BaseModel):
    """What the person calls the app or scanner."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A name is required")
        return value.strip()


def _owner(request: Request) -> str:
    scan_apps.require_enabled()
    owner = get_current_owner_id(request)
    if not owner or owner == "anonymous":
        raise HTTPException(status_code=401, detail="Sign in first")
    return str(owner)


def _connection(row: ApiToken) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "created_at": as_utc(row.created_at),
        "last_used_at": as_utc(row.last_used_at),
    }


@router.get("")
@require_login
def get_scan_apps(request: Request, response: Response, db: DbSession) -> dict[str, Any]:
    """Return the addresses to enter and the connections, without passwords."""
    scan_apps.require_enabled()
    response.headers["Cache-Control"] = "no-store"
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    rows = scan_apps.connections(db, _owner(request)) if settings.auth_enabled else []
    return {
        "webdav_url": f"{base}{WEBDAV_ROOT}/",
        "paperless_url": f"{base}{PAPERLESS_ROOT}",
        "password_needed": bool(settings.auth_enabled),
        "max_file_mb": settings.max_upload_size // (1024 * 1024),
        "connections": [_connection(row) for row in rows],
    }


@router.post("", status_code=201)
@require_login
def add_scan_app(request: Request, response: Response, body: ConnectionBody, db: DbSession) -> dict[str, Any]:
    """Create a connection. Its password is returned once and never again."""
    owner = _owner(request)
    if len(scan_apps.connections(db, owner)) >= scan_apps.MAX_CONNECTIONS:
        raise HTTPException(status_code=409, detail="Too many connections. Remove one you no longer use.")
    response.headers["Cache-Control"] = "no-store"
    row, password = scan_apps.create_connection(db, owner, body.name)
    record_change(db, request, action="scan_app.create", resource_type="api_token", resource_id=int(row.id))
    return {**_connection(row), "password": password}


@router.delete("/{connection_id}", status_code=204)
@require_login
def remove_scan_app(request: Request, connection_id: int, db: DbSession) -> None:
    """Remove a connection. The app or scanner can no longer send anything."""
    if not scan_apps.remove_connection(db, _owner(request), connection_id):
        raise HTTPException(status_code=404, detail="No such connection")
    record_change(db, request, action="scan_app.remove", resource_type="api_token", resource_id=connection_id)
