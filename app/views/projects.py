"""The projects page (#1564)."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from app.views.base import APIRouter, require_login, templates

router = APIRouter()


@router.get("/projects", include_in_schema=False)
@require_login
def projects_page(request: Request) -> HTMLResponse:
    """Render the shell; the projects come from ``GET /api/projects``."""
    return templates.TemplateResponse("projects.html", {"request": request})
