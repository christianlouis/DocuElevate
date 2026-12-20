"""Admin view for outbound webhook endpoint management."""

from fastapi import HTTPException, Request, status

from app.views.base import APIRouter, require_login, settings, templates
from app.views.settings import require_admin_access

router = APIRouter()


@router.get("/admin/webhooks")
@require_login
@require_admin_access
async def webhooks_dashboard(request: Request):
    """Render the admin webhook management dashboard (404 while ``WEBHOOK_ENABLED`` is off)."""
    if not settings.webhook_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return templates.TemplateResponse(
        "webhooks_dashboard.html",
        {"request": request, "page_title": "Webhooks"},
    )
