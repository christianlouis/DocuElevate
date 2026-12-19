"""The "what is coming up" page (#1524)."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from app.views.base import APIRouter, require_login, templates

router = APIRouter()


@router.get("/upcoming", include_in_schema=False)
@require_login
def upcoming_page(request: Request) -> HTMLResponse:
    """Render the shell; the list itself comes from ``GET /api/facts`` so that actions can refresh it."""
    return templates.TemplateResponse("upcoming.html", {"request": request})
