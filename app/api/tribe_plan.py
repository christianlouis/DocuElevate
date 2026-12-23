"""The package of a Tribe for its members, and the Tribe a person is working in (#1503)."""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.tribes import _current_user_id, _require_admin, _require_membership
from app.database import get_db
from app.models import TribeSubscription
from app.utils.active_tribe import choose_tribe, working_tribes
from app.utils.i18n import detect_language, translate
from app.utils.tribe_scope import personal_tribe_id
from app.utils.tribe_subscriptions import (
    PlanChangeError,
    change_plan,
    describe,
    get_subscription,
    tribe_billing_enabled,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tribes", tags=["tribes"])
DbSession = Annotated[Session, Depends(get_db)]


class ActiveTribeUpdate(BaseModel):
    """Body for PUT /api/tribes/active."""

    tribe_id: str | None = Field(min_length=1, max_length=64, description="null = all Tribes")


class TribePlanUpdate(BaseModel):
    """Body for PUT /api/tribes/{tribe_id}/plan."""

    plan_id: str = Field(min_length=1, max_length=50)
    billing_cycle: Literal["monthly", "yearly"] = "monthly"


def plan_change_conflict(request: Request, error: PlanChangeError) -> HTTPException:
    """Return the 409 for a package change that is not possible, in the language of the person."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT, detail=translate(f"tribe_plan.{error}", detect_language(request))
    )


def _package(db: Session, tribe_id: str) -> TribeSubscription:
    subscription = get_subscription(db, tribe_id) if tribe_billing_enabled() else None
    if subscription is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This Tribe has no plan")
    return subscription


@router.get("/active", summary="Tribes to work in, the current one marked")
def get_active_tribe(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the Tribes the person can work in. None is marked while they work in all of them."""
    user_id = _current_user_id(request)
    return {"tribes": working_tribes(db, user_id, detect_language(request))}


@router.put("/active", summary="Choose the Tribe to work in")
def set_active_tribe(request: Request, body: ActiveTribeUpdate, db: DbSession) -> dict[str, Any]:
    """Remember the Tribe to work in; ``null`` for all.

    New uploads on the web go to it and count for its package, and lists and search on the web show only its
    documents. The app does the same by naming the Tribe it shows in the header ``X-DocuElevate-Tribe``. Existing documents do not move, and who may see them does not change.
    """
    user_id = _current_user_id(request)
    if body.tribe_id not in (None, personal_tribe_id(user_id)):
        _require_membership(db, body.tribe_id, user_id)
    choose_tribe(db, user_id, body.tribe_id)
    db.commit()
    return {"tribes": working_tribes(db, user_id, detect_language(request))}


@router.get("/{tribe_id}/plan", summary="Plan, seats and documents of a Tribe")
def get_tribe_plan(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Return the package of a Tribe for its members."""
    membership = _require_membership(db, tribe_id, _current_user_id(request))
    return {**describe(db, _package(db, tribe_id)), "can_manage": membership.role == "admin"}


@router.put("/{tribe_id}/plan", summary="Choose another plan while nothing is paid yet")
def set_tribe_plan(request: Request, tribe_id: str, body: TribePlanUpdate, db: DbSession) -> dict[str, Any]:
    """Switch the plan of the trial. Tribe admins only; a paid plan changes through the payment pages."""
    _require_admin(db, tribe_id, _current_user_id(request))
    subscription = _package(db, tribe_id)
    try:
        change_plan(db, subscription, body.plan_id)
    except PlanChangeError as exc:
        raise plan_change_conflict(request, exc) from exc
    subscription.billing_cycle = body.billing_cycle
    db.commit()
    logger.info("Plan of Tribe %s changed to %s", tribe_id, body.plan_id)
    return {**describe(db, subscription), "can_manage": True}
