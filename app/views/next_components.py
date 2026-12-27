"""Addresses for the new interface: its components (#1750), the report of a rescue page (#1760), the way to it."""

import logging

from fastapi import HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_admin_when_auth_enabled
from app.database import get_db
from app.models import UserProfile
from app.utils.tribe_colors import TRIBE_COLORS
from app.utils.tribe_people import Person
from app.utils.ui_fallbacks import RESCUE, count_fallback
from app.utils.ui_interface import MODE_OFF, NEXT, RESCUE_COOKIE, SESSION_KEY, account_interface, interface_mode
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, Depends, require_login, templates

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/interface/components", include_in_schema=False, dependencies=[Depends(require_admin_when_auth_enabled)])
@require_login
async def next_components(request: Request) -> HTMLResponse:
    """Show every shared component with sample data; administrators only, and not while the new interface is off."""
    if interface_mode() == MODE_OFF:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    names = ("Anna", "Ben", "Mia", "Opa Karl", "Tine", "Maximiliane Hohenstein", "Jo", "Ute")
    people = [Person(name, name, color) for name, color in zip(names, TRIBE_COLORS, strict=True)]
    return templates.TemplateResponse("next/components.html", {"request": request, "people": people})


@router.post("/interface/rescued", include_in_schema=False)
@require_login
async def next_rescued(request: Request) -> Response:
    """Count that a page did not start in a browser. Nothing about the visitor or the page is kept."""
    if interface_mode() != MODE_OFF:
        await run_in_threadpool(count_fallback, RESCUE)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/interface/new", include_in_schema=False)
def open_new_interface(request: Request, db: Session = Depends(get_db)) -> RedirectResponse:
    """Go from the classic to the new interface: the button on every classic page.

    Ends the 30 days of ``/classic`` in this browser. For an account that would still see the classic interface, it
    also saves the choice in the profile. Visitors may use it too. Always goes to the start page.
    """
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER, headers={"Cache-Control": "no-store"})
    if interface_mode() == MODE_OFF:
        return response
    response.delete_cookie(RESCUE_COOKIE, httponly=True, samesite="lax", secure=request.url.scheme == "https")
    owner = get_current_owner_id(request) if get_current_user(request) else None
    if not owner:
        return response
    try:
        profile = db.query(UserProfile).filter(UserProfile.user_id == owner).first()
        if account_interface(str(profile.preferred_interface or "") if profile else None) != NEXT:
            if profile is None:
                profile = UserProfile(user_id=owner)
                db.add(profile)
            profile.preferred_interface = NEXT  # type: ignore[assignment]
            db.commit()
        request.session[SESSION_KEY] = str(profile.preferred_interface or "") if profile else ""
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Could not save the choice of the new interface")
    return response
