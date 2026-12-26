"""View routes for subscription-related pages.

Routes:
  GET /pricing          — public marketing pricing page
  GET /account/plan     — authenticated user's current plan & usage (account area)
"""

import logging
from typing import Any

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.models import Tribe, TribeSubscription
from app.services.referrals import first_year_price, yearly_discount
from app.utils.features import require_hosted_service
from app.utils.i18n import detect_language
from app.utils.money import shown_money
from app.utils.subscription import (
    RANK_ORDER,
    TIER_ORDER,
    apply_pending_subscription_changes,
    get_all_tiers,
    get_tier,
    get_user_tier_id,
    get_user_usage,
)
from app.utils.tribe_inbox import admins as tribe_admins
from app.utils.tribe_scope import tribe_display_name
from app.utils.tribe_subscriptions import billing_subscription, describe
from app.utils.user_scope import get_current_owner_id
from app.views.account_nav import referrals_available
from app.views.base import APIRouter, get_db, render_next_page, require_login, templates

logger = logging.getLogger(__name__)
router = APIRouter()


def _prices(request: Request, tiers: list[dict[str, Any]]) -> dict[str, Any]:
    """The plans for the pricing page of the new interface, with prices as written in the visitor's language."""
    language = detect_language(request)

    def price(tier: dict[str, Any], key: str) -> str:
        return shown_money(round((tier.get(key) or 0) * 100), tier.get("currency") or "EUR", language)

    return {
        "tiers": [
            {**tier, "month": price(tier, "price_monthly"), "year": price(tier, "price_yearly")} for tier in tiers
        ]
    }


@router.get("/pricing", include_in_schema=False, dependencies=[Depends(require_hosted_service)])
async def pricing_page(request: Request, db: Session = Depends(get_db)):
    """Public-facing pricing and plans page."""
    tiers = get_all_tiers(db)
    page = render_next_page(request, "prices.html", lambda: _prices(request, tiers), db)
    if page is not None:
        return page
    return templates.TemplateResponse(
        "pricing.html",
        {
            "request": request,
            "tiers": tiers,
            "tier_order": TIER_ORDER,
        },
    )


def _tribe_plan_page(request: Request, db: Session, owner_id: str, package: TribeSubscription) -> Any:
    """Show the package of the Tribe the person works in; only its admins get the buttons (#1503)."""
    from app.config import settings

    tribe = db.get(Tribe, package.tribe_id)
    return templates.TemplateResponse(
        "tribe/plan.html",
        {
            "request": request,
            "package": describe(db, package),
            "trial_ends_at": package.trial_ends_at,
            "tribe_name": tribe_display_name(tribe, owner_id, detect_language(request)) if tribe else "",
            "tiers": get_all_tiers(db),
            "can_manage": owner_id in tribe_admins(db, str(package.tribe_id)),
            "can_pay": bool(settings.stripe_secret_key),
            "first_year_price": first_year_price if yearly_discount(db, package) else None,
            "recommend_path": "/account/recommend" if referrals_available() else None,
        },
    )


@router.get("/account/plan", include_in_schema=False)
@require_login
async def my_subscription_page(request: Request, db: Session = Depends(get_db)):
    """Authenticated user's subscription status and usage page."""
    from app.config import settings
    from app.models import UserProfile

    owner_id = get_current_owner_id(request) or ""
    package = billing_subscription(db, owner_id)
    if package is not None:
        return _tribe_plan_page(request, db, owner_id, package)

    if settings.multi_user_enabled and owner_id:
        # Apply any pending changes that have become due before rendering
        apply_pending_subscription_changes(db, owner_id)

        tier_id = get_user_tier_id(db, owner_id)
        usage = get_user_usage(db, owner_id)
        profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
        pending_tier_id = profile.subscription_change_pending_tier if profile else None
        pending_date = profile.subscription_change_pending_date if profile else None
        period_start = profile.subscription_period_start if profile else None
    else:
        tier_id = "business"
        usage = None
        pending_tier_id = None
        pending_date = None
        period_start = None

    tier = get_tier(tier_id, db)
    all_tiers = get_all_tiers(db)
    pending_tier = get_tier(pending_tier_id, db) if pending_tier_id else None

    return templates.TemplateResponse(
        "subscription.html",
        {
            "request": request,
            "tier": tier,
            "tier_id": tier_id,
            "usage": usage,
            "all_tiers": all_tiers,
            "multi_user_enabled": settings.multi_user_enabled,
            "owner_id": owner_id,
            "tier_order": RANK_ORDER,
            "pending_tier_id": pending_tier_id,
            "pending_tier": pending_tier,
            "pending_date": pending_date,
            "period_start": period_start,
        },
    )
