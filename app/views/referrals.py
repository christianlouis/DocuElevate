"""The link of somebody who recommends DocuElevate, and the page with that link and what came of it."""

from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.services import referrals
from app.utils.subscription import get_tier
from app.utils.tribe_subscriptions import first_plan_id, offered_plan_ids
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, settings, templates

router = APIRouter()


@router.get("/r/{code}", include_in_schema=False)
def open_link(request: Request, code: str, db: Session = Depends(get_db)) -> RedirectResponse:
    """Remember whose link this is and go on to the sign-up. A wrong code looks the same as a right one."""
    referrals.remember_link(request, db, code[:16].lower())
    return RedirectResponse("/signup", status_code=303, headers={"Cache-Control": "no-store"})


@router.get("/account/recommend", include_in_schema=False)
@require_login
def recommend_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Show the person their own link and their recommendations, without names."""
    owner_id = get_current_owner_id(request)
    if not owner_id or not referrals.program_open():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    context: dict[str, Any] = {
        "request": request,
        "link": f"{base}/r/{referrals.code_of(db, owner_id)}",
        "trial_days": int(get_tier(first_plan_id(offered_plan_ids(db)), db).get("trial_days") or 0),
        "hold_days": referrals.HOLD_DAYS,
        "max_per_year": referrals.MAX_PER_YEAR,
        "recommendations": referrals.overview(db, owner_id),
    }
    return templates.TemplateResponse("account/recommend.html", context, headers={"Cache-Control": "no-store"})
