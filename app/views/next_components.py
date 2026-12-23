"""Addresses that only the new interface has: its components (#1750) and the report of a rescue page (#1760)."""

from fastapi import HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response

from app.auth import require_admin_when_auth_enabled
from app.utils.tribe_colors import TRIBE_COLORS
from app.utils.tribe_people import Person
from app.utils.ui_fallbacks import RESCUE, count_fallback
from app.utils.ui_interface import MODE_OFF, interface_mode
from app.views.base import APIRouter, Depends, require_login, templates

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
