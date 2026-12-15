"""Owner self-service "Privacy and AI" section: privacy rules and the per-account AI switches."""

from fastapi import Request

from app.views.base import APIRouter, require_login, templates

router = APIRouter()


@router.get("/account/privacy", include_in_schema=False)
@require_login
async def privacy_rules_page(request: Request):
    """Render the "Privacy and AI" section of the account area."""
    return templates.TemplateResponse("account/privacy.html", {"request": request})
