"""The first minutes of an account that starts with a trial (#1507): founding a Tribe and connecting one storage.

The pages are ``next/first_steps.html`` and the requests ``/api/onboarding/...``. Everything here can be repeated and
taken back while the setup is open, so nobody ends up with two Tribes or two storages because they went back a step.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    FileRecord,
    InboundAddress,
    IntegrationDirection,
    IntegrationType,
    Tribe,
    TribeInvitation,
    TribeMembership,
    TribeSubscription,
    UserIntegration,
    UserProfile,
)
from app.utils.box_client import box_configured
from app.utils.tribe_subscriptions import TRIAL, billing_subscription, take_package_back

#: Entry of the journey state with the Tribe that was founded in this setup.
FOUNDED_KEY = "founded_tribe_id"

#: Storages with a sign-in of one click: id, name and type of the destination.
_STORAGES: tuple[tuple[str, str, str], ...] = (
    ("dropbox", "Dropbox", IntegrationType.DROPBOX),
    ("google_drive", "Google Drive", IntegrationType.GOOGLE_DRIVE),
    ("onedrive", "OneDrive", IntegrationType.ONEDRIVE),
    ("box", "Box", IntegrationType.BOX),
)


def trial_of(db: Session, owner_id: str | None) -> TribeSubscription | None:
    """Return the running trial this person decides about, or ``None``."""
    from app.utils.tribe_inbox import admins

    package = billing_subscription(db, owner_id)
    if package is None or package.status != TRIAL or package.free_of_charge:
        return None
    return package if owner_id in admins(db, str(package.tribe_id)) else None


# ---------------------------------------------------------------------------
# Founding a Tribe
# ---------------------------------------------------------------------------


def founded_tribe(db: Session, profile: UserProfile, journey: dict[str, Any]) -> Tribe | None:
    """Return the Tribe founded in this setup while it can still be changed: setup open and nobody else in it."""
    tribe_id = journey.get(FOUNDED_KEY)
    if not tribe_id or profile.onboarding_completed:
        return None
    people = db.query(TribeMembership.user_id, TribeMembership.role).filter(TribeMembership.tribe_id == tribe_id).all()
    if [tuple(row) for row in people] != [(profile.user_id, "admin")]:
        return None
    for column in (TribeInvitation.tribe_id, InboundAddress.tribe_id, FileRecord.tribe_id):
        if db.query(column).filter(column == tribe_id).first() is not None:
            return None
    return db.get(Tribe, tribe_id)


def give_up_tribe(db: Session, owner_id: str, tribe: Tribe) -> None:
    """Take back an empty Tribe from :func:`founded_tribe`: its package returns to the person. The caller commits."""
    take_package_back(db, owner_id, str(tribe.id))
    db.query(UserProfile).filter(UserProfile.active_tribe_id == tribe.id).update(
        {UserProfile.active_tribe_id: None}, synchronize_session=False
    )
    db.query(TribeMembership).filter(TribeMembership.tribe_id == tribe.id).delete(synchronize_session=False)
    db.delete(tribe)
    db.flush()


# ---------------------------------------------------------------------------
# Connecting a storage
# ---------------------------------------------------------------------------


def _is_offered(storage: str) -> bool:
    if storage == "dropbox":
        return bool(
            settings.dropbox_allow_global_credentials_for_integrations
            and settings.dropbox_app_key
            and settings.dropbox_app_secret
        )
    if storage == "google_drive":
        return bool(settings.google_drive_client_id and settings.google_drive_client_secret)
    if storage == "box":
        return box_configured()
    return bool(settings.onedrive_client_id and settings.onedrive_client_secret)


def offered_storages() -> list[dict[str, str]]:
    """Return the storages a person can connect with one click, because the operator set up the app for them."""
    return [{"id": key, "name": name, "type": kind} for key, name, kind in _STORAGES if _is_offered(key)]


def _default_config(storage: str) -> dict[str, str]:
    if storage == "google_drive":
        return {"folder_id": ""}
    return {"folder" if storage == "dropbox" else "folder_path": settings.default_storage_path}


def _waiting_destination(request: Request, db: Session, owner_id: str, storage: str) -> int:
    """Return a paused destination without a sign-in, the one of the last attempt if there is one."""
    from app.api.integrations import IntegrationCreate, create_integration

    name, kind = next((name, kind) for key, name, kind in _STORAGES if key == storage)
    waiting = (
        db.query(UserIntegration.id)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.integration_type == kind,
            UserIntegration.is_active.is_(False),
            UserIntegration.credentials.is_(None),
        )
        .order_by(UserIntegration.id)
        .first()
    )
    if waiting is not None:
        return int(waiting[0])
    body = IntegrationCreate(
        direction=IntegrationDirection.DESTINATION,
        integration_type=kind,
        name=name,
        config=_default_config(storage),
        is_active=False,
    )
    return int(create_integration(request, body, db, owner_id)["id"])


async def start_sign_in(request: Request, db: Session, owner_id: str, storage: str) -> str:
    """Prepare a destination and return the address of the provider's sign-in.

    The destination stays paused until the sign-in worked (:func:`switch_on_after_sign_in`), so a sign-in that was
    broken off leaves nothing behind that fails later.

    Raises:
        HTTPException: 404 when the operator did not set up this storage.
    """
    if not _is_offered(storage):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Storage not offered")
    integration_id = _waiting_destination(request, db, owner_id, storage)
    if storage == "google_drive":
        return f"/google-drive-auth-start?integration_id={integration_id}"
    if storage == "box":
        return f"/box-setup?integration_id={integration_id}"
    if storage == "dropbox":
        from app.api.dropbox import start_dropbox_oauth

        answer = await start_dropbox_oauth(request=request, integration_id=integration_id, db=db)
    else:
        from app.views.onedrive import onedrive_auth_start

        answer = await onedrive_auth_start(
            request=request,
            integration_id=integration_id,
            client_id=None,
            client_secret=None,
            tenant_id=None,
            folder_path=None,
            db=db,
        )
    if not isinstance(answer, dict):  # the session ended in between
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return str(answer["authorize_url"])


def waits_for_sign_in(integration: UserIntegration) -> bool:
    """Return whether *integration* is paused only because nobody signed in yet."""
    return not integration.is_active and integration.credentials is None


def switch_on_after_sign_in(integration: UserIntegration) -> None:
    """Switch a destination on with its first sign-in. Call it before the credentials are stored."""
    if waits_for_sign_in(integration):
        integration.is_active = True


def after_sign_in(db: Session, owner_id: str | None, integration_id: int) -> str:
    """Return the page after a sign-in: the folder, or straight on while the first setup is open.

    There the storage starts with the standard folder, which can be changed later.
    """
    back = way_back(db, owner_id)
    return back if back == "/onboarding" else f"/integrations/{integration_id}/folder"


def way_back(db: Session, owner_id: str | None) -> str:
    """Return where a person goes on after connecting a storage: to the setup while it is open."""
    if not owner_id:
        return "/integrations"
    setup_open = UserProfile.user_id == owner_id, UserProfile.onboarding_completed.is_(False)
    return "/onboarding" if db.query(UserProfile.id).filter(*setup_open).first() else "/integrations"
