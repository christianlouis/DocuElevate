"""Browse, create and choose the folder of a connected Dropbox, Google Drive or OneDrive integration (#1040)."""

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.api.integrations import (
    CurrentOwner,
    DbSession,
    IntegrationUpdate,
    _decode_credentials,
    update_integration,
)
from app.models import UserIntegration
from app.services import cloud_folders
from app.services.cloud_folders import CloudFolderError
from app.utils.borrowed_credentials import is_borrowed_for
from app.utils.i18n import detect_language, translate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/integrations", tags=["integrations"])

_STATUS = {
    "not_connected": status.HTTP_409_CONFLICT,
    "expired": status.HTTP_409_CONFLICT,
    "name_taken": status.HTTP_409_CONFLICT,
    "denied": status.HTTP_403_FORBIDDEN,
    "read_only": status.HTTP_403_FORBIDDEN,
    "not_found": status.HTTP_404_NOT_FOUND,
    "unsupported": status.HTTP_400_BAD_REQUEST,
    "invalid_name": 422,
    "app": status.HTTP_503_SERVICE_UNAVAILABLE,
    "unreachable": status.HTTP_502_BAD_GATEWAY,
}


class NewFolder(BaseModel):
    """A folder to create: where, and its name."""

    parent: str = Field(default="", max_length=2000)
    name: str = Field(min_length=1, max_length=255)


class ChosenFolder(BaseModel):
    """The reference of the chosen folder. Empty means the top of the account."""

    folder: str = Field(default="", max_length=2000)


def _problem(request: Request, exc: CloudFolderError, provider: str) -> HTTPException:
    """Turn a problem into an answer with a stable code and a text in the person's language."""
    locale = detect_language(request)
    name = translate(f"integrations.source_{provider}", locale) if provider else ""
    return HTTPException(
        status_code=_STATUS.get(exc.code, status.HTTP_502_BAD_GATEWAY),
        detail={"code": exc.code, "message": translate(f"folder_picker.error_{exc.code}", locale, provider=name)},
    )


def _account(
    request: Request, db: DbSession, integration_id: int, owner_id: str
) -> tuple[cloud_folders.FolderAccount, str]:
    """Open the account of the caller's own integration. Someone else's account is never opened (#1596)."""
    row = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    if is_borrowed_for(db, row, owner_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=translate("integrations.borrowed_locked", detect_language(request)),
        )
    try:
        config = json.loads(row.config or "{}")
    except (json.JSONDecodeError, TypeError):
        config = {}
    provider = cloud_folders.folder_provider(row, config) or ""
    try:
        return cloud_folders.open_account(db, row, config, _decode_credentials(row.credentials) or {}), provider
    except CloudFolderError as exc:
        raise _problem(request, exc, provider) from exc


@router.get("/{integration_id}/folders", summary="Browse the folders of a connected account")
def list_folders(
    integration_id: int,
    request: Request,
    db: DbSession,
    owner_id: CurrentOwner,
    folder: str | None = Query(default=None, max_length=2000),
) -> dict[str, Any]:
    """List the folders in *folder*; without it, open the folder the integration uses now."""
    account, provider = _account(request, db, integration_id, owner_id)
    try:
        return cloud_folders.browse(account, folder)
    except CloudFolderError as exc:
        raise _problem(request, exc, provider) from exc


@router.post(
    "/{integration_id}/folders", status_code=status.HTTP_201_CREATED, summary="Create a folder in a connected account"
)
def create_folder(
    integration_id: int, body: NewFolder, request: Request, db: DbSession, owner_id: CurrentOwner
) -> dict[str, str]:
    """Create one folder. An existing folder of that name is reported and left alone."""
    account, provider = _account(request, db, integration_id, owner_id)
    try:
        created = cloud_folders.create_folder(account, body.parent, body.name)
    except CloudFolderError as exc:
        raise _problem(request, exc, provider) from exc
    logger.info("Created a %s folder for integration %d", provider, integration_id)
    return {"ref": created.ref, "name": created.name}


@router.put("/{integration_id}/folder", summary="Use a folder of the connected account")
def choose_folder(
    integration_id: int, body: ChosenFolder, request: Request, db: DbSession, owner_id: CurrentOwner
) -> dict[str, Any]:
    """Save an existing folder. This takes the same path as a change in the dashboard, so a true-up starts too."""
    account, provider = _account(request, db, integration_id, owner_id)
    try:
        config = cloud_folders.chosen_config(account, body.folder)
    except CloudFolderError as exc:
        raise _problem(request, exc, provider) from exc
    return update_integration(integration_id, request, IntegrationUpdate(config=config), db, owner_id)
