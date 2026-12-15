"""Admin view: shared Tribes (families, teams) and their AI key."""

import logging

from fastapi import Request, status
from fastapi.responses import RedirectResponse

from app.auth import get_admin_user
from app.views.base import APIRouter, require_login, settings, templates

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/admin/tribes")
@require_login
async def admin_tribes_page(request: Request):
    """List shared Tribes; the instance admin creates them, manages members and sets the AI key."""
    if get_admin_user(request) is None:
        logger.warning("Non-admin user attempted to access /admin/tribes")
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(
        "admin/tribes.html",
        {"request": request, "app_version": settings.version},
    )
