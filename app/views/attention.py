"""Work lists for the signed-in user's documents."""

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.utils.attention import build_delivery_list, build_failed_list
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, templates

router = APIRouter()


@router.get("/attention/delivery", include_in_schema=False)
@require_login
def delivery_documents(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Show incomplete deliveries by destination and cause."""
    delivery = build_delivery_list(db, request, get_current_owner_id(request))
    return templates.TemplateResponse("attention/delivery.html", {"request": request, "delivery": delivery})


@router.get("/attention/failed", include_in_schema=False)
@require_login
def failed_documents(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Show processing failures and the actions available for each cause."""
    failed = build_failed_list(db, request, get_current_owner_id(request))
    return templates.TemplateResponse(
        "attention/failed.html",
        {"request": request, "failed": failed, "allow_file_delete": settings.allow_file_delete},
    )
