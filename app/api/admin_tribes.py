"""Instance admin API for shared Tribes (#1431).

A Tribe is the customer unit of a hosted instance: a family or a small team.
Users can only join a Tribe through an invitation, and nothing let the operator
start one. These endpoints let the instance admin create a shared Tribe, add or
remove members and see each Tribe's AI settings and AI key at a glance. The key
itself is set through ``PUT /api/tribes/{id}/ai-key`` and is never returned.

Personal Tribes (one per account) and the intake quarantine are not shown and
cannot be changed here.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.tribes import require_free_seat
from app.database import get_db
from app.models import (
    DEFAULT_TENANT_ID,
    QUARANTINE_TRIBE_ID,
    Tenant,
    Tribe,
    TribeMembership,
    TribeSettings,
    UserProfile,
)
from app.utils.tribe_departure import count_visible_to_others, end_membership, moved_ids, refresh_search
from app.utils.tribe_scope import canonical_tribe_name, new_tribe_id, personal_tribe_id
from app.utils.tribe_subscriptions import (
    describe,
    get_subscription,
    offered_plan_ids,
    set_by_operator,
    tribe_billing_enabled,
)
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/tribes", tags=["admin-tribes"])

DbSession = Annotated[Session, Depends(get_db)]


def _require_admin(request: Request) -> dict:
    """Ensure the caller is an instance admin. Raises 403 otherwise."""
    from app.auth import require_admin as _central_require_admin

    return _central_require_admin(request)


AdminUser = Annotated[dict, Depends(_require_admin)]


class TribeCreate(BaseModel):
    """Body for creating a shared Tribe."""

    name: str = Field(min_length=1, max_length=255, description="Display name, unique per tenant")
    admin_user_id: str = Field(min_length=1, max_length=320, description="Account that becomes the Tribe admin")


class TribeMemberAdd(BaseModel):
    """Body for adding an existing account to a Tribe."""

    user_id: str = Field(min_length=1, max_length=320)
    role: Literal["member", "routing_manager", "admin"] = "member"


class TribePackageUpdate(BaseModel):
    """Body for setting the package of a Tribe as the operator (#1503)."""

    plan_id: str = Field(min_length=1, max_length=50)
    free_of_charge: bool = Field(default=False, description="The Tribe never pays and its plan never runs out.")


def _actor(request: Request, admin: dict) -> str:
    """Return the id that is stored as the actor of a change."""
    return get_current_owner_id(request) or str(admin.get("preferred_username") or admin.get("email") or "admin")


def _known_user_ids(db: Session) -> list[str]:
    """Return every account id the instance knows (profiles and Tribe memberships)."""
    ids = {row[0] for row in db.query(UserProfile.user_id).all() if row[0]}
    ids |= {row[0] for row in db.query(TribeMembership.user_id).distinct().all() if row[0]}
    return sorted(ids, key=str.casefold)


def _is_personal(tribe: Tribe, member_ids: list[str]) -> bool:
    return any(tribe.id == personal_tribe_id(user_id, tribe.tenant_id) for user_id in member_ids)


def _shared_tribe(db: Session, tribe_id: str) -> Tribe:
    """Return a shared Tribe or raise 404 for unknown, personal and quarantine Tribes."""
    tribe = db.get(Tribe, tribe_id)
    if tribe is None or tribe.id == QUARANTINE_TRIBE_ID:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe not found")
    members = [m.user_id for m in db.query(TribeMembership).filter(TribeMembership.tribe_id == tribe_id).all()]
    if _is_personal(tribe, members):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe not found")
    return tribe


def _tribe_payload(db: Session, tribe: Tribe, memberships: list[TribeMembership]) -> dict[str, Any]:
    from app.utils.ai_consent import default_ai_enabled
    from app.utils.user_ai import TRIBE_KEY_PROVIDERS

    row = db.get(TribeSettings, tribe.id)
    package = get_subscription(db, tribe.id) if tribe_billing_enabled() else None
    choice = row.ai_default_enabled if row is not None else None
    key_set = bool(row is not None and row.ai_key_provider and row.ai_key_encrypted)
    return {
        "id": tribe.id,
        "name": tribe.name,
        "tenant_id": tribe.tenant_id,
        "created_at": tribe.created_at.isoformat() if tribe.created_at else None,
        "members": [
            {"user_id": m.user_id, "role": m.role}
            for m in sorted(memberships, key=lambda m: (m.role != "admin", m.user_id.casefold()))
        ],
        "ai_default_enabled": choice,
        "ai_default_effective": default_ai_enabled() if choice is None else bool(choice),
        "tribe_source_ai_policy": (row.tribe_source_ai_policy if row is not None else None) or "default_on",
        "ai_key": {
            "configured": key_set,
            "provider": row.ai_key_provider if key_set and row is not None else None,
            "provider_label": TRIBE_KEY_PROVIDERS.get(row.ai_key_provider or "") if key_set and row else None,
            "model": row.ai_key_model if key_set and row is not None else None,
        },
        "package": describe(db, package) if package is not None else None,
    }


@router.get("")
def list_shared_tribes(request: Request, admin: AdminUser, db: DbSession) -> dict[str, Any]:
    """List shared Tribes with members, AI settings and key status, plus the known accounts."""
    memberships: dict[str, list[TribeMembership]] = {}
    for membership in db.query(TribeMembership).all():
        memberships.setdefault(membership.tribe_id, []).append(membership)
    tribes = []
    for tribe in db.query(Tribe).order_by(Tribe.name).all():
        members = memberships.get(tribe.id, [])
        if tribe.id == QUARANTINE_TRIBE_ID or _is_personal(tribe, [m.user_id for m in members]):
            continue
        tribes.append(_tribe_payload(db, tribe, members))
    plans = offered_plan_ids(db) if tribe_billing_enabled() else []
    return {"tribes": tribes, "users": _known_user_ids(db), "plans": plans}


@router.post("", status_code=status.HTTP_201_CREATED)
def create_shared_tribe(request: Request, body: TribeCreate, admin: AdminUser, db: DbSession) -> dict[str, Any]:
    """Create a shared Tribe with one existing account as its admin."""
    name = " ".join(body.name.split())
    admin_user_id = body.admin_user_id.strip()
    if not name or not canonical_tribe_name(name):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A name is required")
    if admin_user_id not in _known_user_ids(db):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown account")

    existing_names = {
        canonical_tribe_name(t.name)
        for t in db.query(Tribe).filter(Tribe.tenant_id == DEFAULT_TENANT_ID).all()
        if t.name
    }
    if canonical_tribe_name(name) in existing_names:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A Tribe with this name already exists")
    tribe_id = new_tribe_id(db, name)

    if db.get(Tenant, DEFAULT_TENANT_ID) is None:
        db.add(Tenant(id=DEFAULT_TENANT_ID, name="Default tenant"))
        db.flush()
    tribe = Tribe(id=tribe_id, tenant_id=DEFAULT_TENANT_ID, name=name)
    db.add(tribe)
    db.flush()
    membership = TribeMembership(tenant_id=DEFAULT_TENANT_ID, tribe_id=tribe_id, user_id=admin_user_id, role="admin")
    db.add(membership)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="A Tribe with this name already exists"
        ) from exc

    _audit(db, request, admin, "tribe.create", tribe_id, {"name": name, "admin": admin_user_id})
    logger.info("Instance admin created shared Tribe %s", tribe_id)
    return _tribe_payload(db, tribe, [membership])


@router.post("/{tribe_id}/members", status_code=status.HTTP_201_CREATED)
def add_tribe_member(
    request: Request, tribe_id: str, body: TribeMemberAdd, admin: AdminUser, db: DbSession
) -> dict[str, Any]:
    """Add an existing account to a shared Tribe (no invitation needed for the operator)."""
    tribe = _shared_tribe(db, tribe_id)
    user_id = body.user_id.strip()
    if user_id not in _known_user_ids(db):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown account")
    exists = (
        db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id == user_id)
        .first()
    )
    if exists is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Already a member")
    require_free_seat(request, db, tribe_id, user_id)
    db.add(TribeMembership(tenant_id=tribe.tenant_id, tribe_id=tribe_id, user_id=user_id, role=body.role))
    db.commit()
    _audit(db, request, admin, "tribe.member_add", tribe_id, {"member": user_id, "role": body.role})
    members = db.query(TribeMembership).filter(TribeMembership.tribe_id == tribe_id).all()
    return _tribe_payload(db, tribe, members)


@router.put("/{tribe_id}/package")
def set_tribe_package(
    request: Request, tribe_id: str, body: TribePackageUpdate, admin: AdminUser, db: DbSession
) -> dict[str, Any]:
    """Set the plan of a Tribe and whether it is free of charge. A plan paid through Stripe is left alone."""
    tribe = _shared_tribe(db, tribe_id)
    if not tribe_billing_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plans per Tribe are switched off")
    if body.plan_id not in offered_plan_ids(db):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown plan")
    package = get_subscription(db, tribe_id)
    if package is not None and package.stripe_subscription_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This Tribe pays through Stripe")
    set_by_operator(db, tribe_id, body.plan_id, body.free_of_charge)
    db.commit()
    _audit(db, request, admin, "tribe.package", tribe_id, body.model_dump())
    members = db.query(TribeMembership).filter(TribeMembership.tribe_id == tribe_id).all()
    return _tribe_payload(db, tribe, members)


@router.get("/{tribe_id}/members/{user_id}/departure")
def preview_tribe_departure(tribe_id: str, user_id: str, admin: AdminUser, db: DbSession) -> dict[str, int]:
    """Say how many documents the others no longer see when this account is removed from the Tribe."""
    _shared_tribe(db, tribe_id)
    if db.query(TribeMembership.id).filter_by(tribe_id=tribe_id, user_id=user_id).first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not a member")
    return {"documents": count_visible_to_others(db, tribe_id, user_id)}


@router.delete("/{tribe_id}/members/{user_id}")
def remove_tribe_member(
    request: Request, tribe_id: str, user_id: str, admin: AdminUser, db: DbSession
) -> dict[str, Any]:
    """Remove an account from a shared Tribe; the last admin cannot be removed."""
    tribe = _shared_tribe(db, tribe_id)
    membership = (
        db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id == user_id)
        .first()
    )
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not a member")
    if membership.role == "admin":
        admins = (
            db.query(TribeMembership)
            .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.role == "admin")
            .count()
        )
        if admins <= 1:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A Tribe must retain an administrator")
    departure = end_membership(db, membership, removed_by=_actor(request, admin))
    db.commit()
    refresh_search(db, departure)
    _audit(
        db,
        request,
        admin,
        "tribe.member_remove",
        tribe_id,
        {"member": user_id, "departure": departure.id, "documents_moved": len(moved_ids(departure))},
    )
    members = db.query(TribeMembership).filter(TribeMembership.tribe_id == tribe_id).all()
    return _tribe_payload(db, tribe, members)


def _audit(db: Session, request: Request, admin: dict, action: str, tribe_id: str, details: dict[str, Any]) -> None:
    """Write an audit entry; a failing audit log must not undo the change."""
    try:
        from app.utils.audit_service import record_event

        client = getattr(request, "client", None)
        record_event(
            db,
            action=action,
            user=_actor(request, admin),
            resource_type="tribe",
            resource_id=tribe_id,
            ip_address=getattr(client, "host", None) if client else None,
            details=details,
        )
    except Exception:  # noqa: BLE001 - audit is best effort here
        db.rollback()
        logger.warning("Could not write audit entry for %s on Tribe %s", action, tribe_id)
