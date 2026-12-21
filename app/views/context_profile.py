"""Account page for the context profile (#1579); state and actions come from ``/api/account/context``."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from app.views.base import APIRouter, require_login, templates

router = APIRouter()


@router.get("/account/context", include_in_schema=False)
@require_login
def context_profile_page(request: Request) -> HTMLResponse:
    """Render the context profile form."""
    return templates.TemplateResponse("account/context_profile.html", {"request": request})
