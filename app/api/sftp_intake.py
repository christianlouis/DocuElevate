"""Manage the signed-in account's login for the SFTP intake service (#1707)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.models import SftpCredential
from app.services import sftp_credentials
from app.utils.times import as_utc
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/sftp-intake", tags=["SFTP intake"])
DbSession = Annotated[Session, Depends(get_db)]


class PublicKeyBody(BaseModel):
    """One OpenSSH public key line."""

    model_config = ConfigDict(extra="forbid")
    public_key: str = Field(min_length=20, max_length=16384)


def _owner(request: Request) -> str:
    if not settings.sftp_intake_enabled:
        raise HTTPException(status_code=404, detail="SFTP intake is not enabled")
    owner = get_current_owner_id(request)
    if not owner or owner == "anonymous":
        raise HTTPException(status_code=401, detail="Sign in first")
    return str(owner)


def _iso(value: datetime | None) -> str | None:
    utc = as_utc(value)
    return utc.isoformat() if utc else None


def _state(credential: SftpCredential | None) -> dict[str, Any]:
    info = sftp_credentials.connection_info()
    return {
        "host": info.host,
        "port": info.port,
        "max_file_mb": settings.sftp_intake_max_file_mb,
        "username": credential.username if credential else None,
        "has_password": bool(credential and credential.password_hash),
        "public_key_fingerprint": credential.public_key_fingerprint if credential else None,
        "created_at": _iso(credential.created_at) if credential else None,
        "last_login_at": _iso(credential.last_login_at) if credential else None,
    }


@router.get("")
@require_login
def get_sftp_login(request: Request, response: Response, db: DbSession) -> dict[str, Any]:
    """Connection details and the state of the login, without secrets."""
    response.headers["Cache-Control"] = "no-store"
    return _state(sftp_credentials.get_credential(db, _owner(request)))


@router.post("/password")
@require_login
def new_sftp_password(request: Request, response: Response, db: DbSession) -> dict[str, Any]:
    """Create the login or replace its password. The password is returned once and never again."""
    response.headers["Cache-Control"] = "no-store"
    credential, password = sftp_credentials.create_or_rotate_password(db, _owner(request))
    return {**_state(credential), "password": password}


@router.put("/public-key")
@require_login
def set_sftp_public_key(request: Request, body: PublicKeyBody, db: DbSession) -> dict[str, Any]:
    """Add or replace the public key of the login."""
    owner = _owner(request)
    try:
        credential = sftp_credentials.set_public_key(db, owner, body.public_key)
    except sftp_credentials.InvalidPublicKey as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return _state(credential)


@router.delete("/public-key")
@require_login
def remove_sftp_public_key(request: Request, db: DbSession) -> dict[str, Any]:
    """Remove the public key; the password (if any) keeps working."""
    owner = _owner(request)
    if sftp_credentials.get_credential(db, owner) is None:
        raise HTTPException(status_code=404, detail="No SFTP login")
    return _state(sftp_credentials.set_public_key(db, owner, None))


@router.delete("")
@require_login
def revoke_sftp_login(request: Request, db: DbSession) -> dict[str, Any]:
    """Delete the login. Scanners using it stop working at once."""
    owner = _owner(request)
    if not sftp_credentials.revoke(db, owner):
        raise HTTPException(status_code=404, detail="No SFTP login")
    return _state(None)
