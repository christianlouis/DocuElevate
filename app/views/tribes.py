"""Self-service Tribe membership and invitation journey."""

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.views.base import APIRouter, get_db, require_login, templates
from app.views.next_tribe import next_tribe_page

router = APIRouter()


@router.get("/account/tribes", include_in_schema=False)
@require_login
def tribes_page(request: Request, db: Session = Depends(get_db)):
    """Render the tenant-safe Tribe management page."""
    return next_tribe_page(request, db) or templates.TemplateResponse("tribes.html", {"request": request})
