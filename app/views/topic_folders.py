"""Account page for own topic folders (#1609); state and actions come from ``/api/account/topic-folders``."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from app.views.base import APIRouter, require_login, templates

router = APIRouter()


@router.get("/account/topic-folders", include_in_schema=False)
@require_login
def topic_folders_page(request: Request) -> HTMLResponse:
    """Render the topic folder list editor."""
    return templates.TemplateResponse("account/topic_folders.html", {"request": request})
