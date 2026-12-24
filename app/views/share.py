"""Public view for accessing a shared document link.

This route does NOT require authentication — it is the landing page
that link recipients visit.  The classic page fetches link metadata via the
public ``/api/share/{token}/info`` JSON endpoint and then renders the
appropriate download UI (password gate or direct download button). The new
one (#1863) gets the same data from the server.
"""

import logging
import pathlib
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.shared_links import _is_link_valid, get_shared_link_info
from app.models import SharedLink
from app.utils.branding import register_brand
from app.utils.features import require_feature
from app.views.base import follow_account, get_db, render_next_page

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_feature("sharing"))])

_templates_dir = pathlib.Path(__file__).parents[2] / "frontend" / "templates"
templates = Jinja2Templates(directory=str(_templates_dir))
register_brand(templates)


def _sharer(token: str, db: Session) -> str | None:
    """Return the account that made the link, as long as the link works."""
    try:
        link = db.query(SharedLink).filter(SharedLink.token == token).first()
    except SQLAlchemyError:
        logger.warning("Could not look up a shared link for its page")
        db.rollback()
        return None
    return str(link.owner_id) if link is not None and _is_link_valid(link) else None


def _shared(token: str, db: Session) -> dict[str, Any]:
    """Return what the new page shows: the public data of the link, or nothing but that it is closed."""
    try:
        info = get_shared_link_info(token, db)
    except HTTPException:
        info = {"is_valid": False}
    if not info["is_valid"]:
        return {"link": None}
    left = max(info["max_views"] - info["view_count"], 0) if info["max_views"] else None
    return {"link": info, "left": left, "token": token}


@router.get("/share/{token}")
def shared_link_view(request: Request, token: str, db: Session = Depends(get_db)) -> Any:
    """Render the public share landing page for a given token."""

    def build() -> dict[str, Any]:
        return _shared(token, db)

    follow_account(request, db, _sharer(token, db))
    page = render_next_page(request, "shared.html", build, db)
    return page or templates.TemplateResponse(request, "shared_link_view.html", context={"token": token})
