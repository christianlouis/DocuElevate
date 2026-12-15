"""Setup hub: one page that links to every one-time setup page of a user."""

from fastapi import Request

from app.views.base import APIRouter, require_login, templates
from app.views.main_nav import SETUP_HOME_PATH

router = APIRouter()


@router.get(SETUP_HOME_PATH, include_in_schema=False)
@require_login
async def setup_hub(request: Request):
    """Render the setup hub; the cards come from ``app/views/main_nav.py``."""
    return templates.TemplateResponse("setup_hub.html", {"request": request})
