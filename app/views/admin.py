"""Admin area landing page."""

import logging

from fastapi import Request, status
from fastapi.responses import RedirectResponse

from app.auth import get_admin_user
from app.views.base import APIRouter, require_login, settings, templates

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/admin", include_in_schema=False)
@require_login
async def admin_home(request: Request):
    """Render the admin landing page with all admin pages grouped by topic."""
    if get_admin_user(request) is None:
        logger.warning("Non-admin user attempted to access /admin")
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    return templates.TemplateResponse(
        "admin/overview.html",
        {
            "request": request,
            "app_version": settings.version,
            "build_date": getattr(settings, "build_date", None),
            "git_sha": (getattr(settings, "git_sha", "") or "")[:7],
        },
    )
