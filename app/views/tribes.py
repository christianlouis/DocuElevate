"""Self-service Tribe membership and invitation journey."""

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.api.reading_grants import overview
from app.config import settings
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, templates
from app.views.next_tribe import next_tribe_page

router = APIRouter()


@router.get("/account/tribes", include_in_schema=False)
@require_login
def tribes_page(request: Request, db: Session = Depends(get_db)):
    """Render the tenant-safe Tribe management page."""
    return next_tribe_page(request, db) or templates.TemplateResponse("tribes.html", {"request": request})


@router.get("/account/readers", include_in_schema=False)
@require_login
def readers_page(request: Request, db: Session = Depends(get_db)):
    """Render who may read all letters of the signed-in user, and whose letters they may read."""
    owner_id = get_current_owner_id(request)
    if not owner_id or not settings.multi_user_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    return templates.TemplateResponse("account/readers.html", {"request": request, "people": overview(db, owner_id)})
