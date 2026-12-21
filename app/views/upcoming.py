"""The "what is coming up" page (#1524)."""

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse

from app.utils.features import require_feature
from app.views.base import APIRouter, require_login, templates

router = APIRouter(dependencies=[Depends(require_feature("tax_and_deadlines"))])


@router.get("/upcoming", include_in_schema=False)
@require_login
def upcoming_page(request: Request) -> HTMLResponse:
    """Render the shell; the list itself comes from ``GET /api/facts`` so that actions can refresh it."""
    return templates.TemplateResponse("upcoming.html", {"request": request})


@router.get("/contracts", include_in_schema=False)
@require_login
def contracts_page(request: Request) -> HTMLResponse:
    """Render the contracts overview (#1531); the rows come from ``GET /api/contracts``."""
    return templates.TemplateResponse("contracts.html", {"request": request})
