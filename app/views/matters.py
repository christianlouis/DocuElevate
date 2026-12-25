"""Pages of the matters: the list, and one page per matter (#1937)."""

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.utils.ui_interface import NEXT, resolve_interface, show_new_page
from app.views import next_matters
from app.views.base import APIRouter, require_login

router = APIRouter()

#: Matters have pages in the new interface only, and open in it for everybody. Its list of letters appears instead
#: where the new interface is switched off, or after ``/classic``.
CLASSIC_PATH = "/files?ui=classic"


@router.get(next_matters.MATTERS_PATH, include_in_schema=False)
@require_login
def matters_page(
    request: Request, status: str = "open", offset: int = Query(default=0, ge=0), db: Session = Depends(get_db)
) -> Response:
    """Show the matters that are open or waiting, or with ``?status=done`` those that are done."""
    show_new_page(request)
    page = next_matters.matters_page(request, db, status == "done", offset)
    return page or RedirectResponse(CLASSIC_PATH, status_code=302)


@router.get(next_matters.MATTERS_PATH + "/{matter_id}", include_in_schema=False)
@require_login
def matter_page(request: Request, matter_id: int, db: Session = Depends(get_db)) -> Response:
    """Show one matter. One the person may not see looks like one that does not exist."""
    show_new_page(request)
    matter = next_matters.find(db, request, matter_id)
    if matter is None and resolve_interface(request) == NEXT:
        raise HTTPException(status_code=404, detail="Matter not found")
    page = next_matters.matter_page(request, db, matter) if matter is not None else None
    return page or RedirectResponse(CLASSIC_PATH, status_code=302)
