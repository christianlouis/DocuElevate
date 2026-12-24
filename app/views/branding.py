"""Pages for the own look of the instance and of a Tribe, its files and its sign-in address (#1442)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import get_admin_user
from app.models import Branding, Tribe
from app.utils.branding import CORNERS, FILE_PATH, FONTS, INSTANCE, SESSION_KEY, is_brandable, read_file
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, settings, templates
from app.views.tribe_manage import TRIBE_MANAGE_PATH, managed_tribes

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(FILE_PATH + "/{file_id}", include_in_schema=False)
def branding_file(file_id: str, db: Session = Depends(get_db)) -> Response:
    """Serve a logo, icon or font. Its address changes with every upload, so browsers may keep it for good."""
    stored = read_file(db, file_id)
    if stored is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    return Response(
        content=bytes(stored.data),
        media_type=str(stored.content_type),
        headers={"Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/t/{address}", include_in_schema=False)
def tribe_sign_in(request: Request, address: str, db: Session = Depends(get_db)) -> Response:
    """Open the sign-in page in the look of a Tribe.

    An unknown address, and one the operator does not allow, just open the normal sign-in page. So nobody can find
    out here which Tribes exist.
    """
    instance = db.get(Branding, INSTANCE)
    known = db.query(Branding.scope).filter(Branding.login_slug == address.lower()).first()
    if known and instance is not None and instance.tribes_public and instance.tribes_allowed:
        request.session[SESSION_KEY] = address.lower()
    else:
        request.session.pop(SESSION_KEY, None)
    return RedirectResponse(url="/" if request.session.get("user") else "/login", status_code=status.HTTP_302_FOUND)


def _page(request: Request, template: str, api_base: str, **context: Any) -> Response:
    return templates.TemplateResponse(
        template,
        {
            "request": request,
            "app_version": settings.version,
            "api_base": api_base,
            "fonts": {key: font[0] for key, font in FONTS.items()},
            "corners": list(CORNERS),
            **context,
        },
    )


@router.get("/admin/branding")
@require_login
async def admin_branding_page(request: Request) -> Response:
    """Look of the instance, for the operator."""
    if settings.auth_enabled and get_admin_user(request) is None:
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    return _page(request, "admin/branding.html", "/api/admin/branding", tribe=None)


@router.get("/admin/tribes/{tribe_id}/branding")
@require_login
async def admin_tribe_branding_page(request: Request, tribe_id: str, db: Session = Depends(get_db)) -> Response:
    """Look of one Tribe, for the operator who sets it up for a customer."""
    if get_admin_user(request) is None:
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    tribe = db.get(Tribe, tribe_id)
    if tribe is None or not is_brandable(db, tribe):
        return RedirectResponse(url="/admin/tribes", status_code=status.HTTP_302_FOUND)
    shown = {"id": tribe.id, "name": tribe.name}
    return _page(request, "admin/branding.html", f"/api/tribes/{tribe.id}/branding", tribe=shown)


@router.get(TRIBE_MANAGE_PATH + "/{tribe_id}/branding")
@require_login
async def tribe_branding_page(request: Request, tribe_id: str, db: Session = Depends(get_db)) -> Response:
    """Look of a Tribe, for its admins; everyone else goes back to the list."""
    owner_id = get_current_owner_id(request)
    tribes = managed_tribes(db, owner_id) if owner_id else []
    current = next((tribe for tribe in tribes if tribe["id"] == tribe_id), None)
    if current is None:
        return RedirectResponse(url=TRIBE_MANAGE_PATH, status_code=status.HTTP_302_FOUND)
    return _page(
        request,
        "tribe/branding.html",
        f"/api/tribes/{current['id']}/branding",
        tribe=current,
        back_path=f"{TRIBE_MANAGE_PATH}/{current['id']}",
    )
