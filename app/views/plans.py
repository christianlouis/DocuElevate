"""View routes for admin plan management pages."""

import logging

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.routing import APIRouter

from app.auth import get_admin_user, require_login
from app.views.base import templates

logger = logging.getLogger(__name__)
router = APIRouter()


def _admin_page(request: Request, template: str) -> Response:
    """Render *template* for administrators; send everyone else to the home page."""
    if get_admin_user(request) is None:
        logger.warning("Non-admin user attempted to access %s", request.url.path)
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(template, {"request": request})


@router.get("/admin/plans", response_class=HTMLResponse)
@require_login
async def plan_designer(request: Request) -> Response:
    """Admin Plan Designer page."""
    return _admin_page(request, "admin_plans.html")


@router.get("/admin/stripe-wizard", response_class=HTMLResponse)
@require_login
async def stripe_wizard(request: Request) -> Response:
    """Admin Stripe Setup Wizard page."""
    return _admin_page(request, "admin_stripe_wizard.html")
