"""The guided setup (#1607): four questions, then the next steps."""

from fastapi import Depends, Request
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse

from app.services.setup_interview import GUIDED_SETUP_PATH, examples, overview
from app.utils.i18n import detect_language
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, templates

router = APIRouter()


@router.get(GUIDED_SETUP_PATH, include_in_schema=False)
@require_login
def guided_setup_page(request: Request, db: Session = Depends(get_db)):
    """Render the questions, or the result when they are answered already."""
    owner_id = get_current_owner_id(request)
    if not owner_id:
        # Without accounts there is nobody to keep the answers for.
        return RedirectResponse(url="/setup/overview", status_code=302)
    locale = detect_language(request)
    return templates.TemplateResponse(
        "setup/guided.html",
        {
            "request": request,
            "overview": overview(db, request, owner_id, locale),
            "examples": examples(db, request, owner_id, locale),
        },
    )
