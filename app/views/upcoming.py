"""The "what is coming up" page (#1524)."""

from fastapi import Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.utils.features import require_feature
from app.views import next_tax
from app.views.base import APIRouter, require_login, templates

router = APIRouter(dependencies=[Depends(require_feature("tax_and_deadlines"))])


@router.get("/upcoming", include_in_schema=False)
@require_login
def upcoming_page(
    request: Request,
    status: str = "open",
    offset: int = Query(default=0, ge=0),
    view: str = "list",
    month: str = "",
    day: str = "",
    db: Session = Depends(get_db),
) -> Response:
    """Render the list, or one month as a calendar (``view=calendar``, with ``month=2027-01`` or ``day=2027-01-15``).

    The classic interface has only the list: a shell whose rows come from ``GET /api/facts``.
    """
    if view == "calendar" and status != "done":
        page = next_tax.calendar_page(request, db, month, day)
    else:
        page = next_tax.upcoming_page(request, db, status == "done", offset)
    if page is not None:
        return page
    return templates.TemplateResponse("upcoming.html", {"request": request})


@router.get("/contracts", include_in_schema=False)
@require_login
def contracts_page(request: Request) -> HTMLResponse:
    """Render the contracts overview (#1531); the rows come from ``GET /api/contracts``."""
    return templates.TemplateResponse("contracts.html", {"request": request})
