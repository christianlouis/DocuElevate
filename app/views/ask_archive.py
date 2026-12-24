"""Page to ask questions about the whole archive (#478). The answers come from ``/api/knowledge/chat``."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.utils.ai_consent import ai_enabled_for_owner
from app.utils.features import archive_questions_enabled
from app.utils.user_scope import get_current_owner_id
from app.views.base import get_db, require_login, templates

ASK_ARCHIVE_PATH = "/ask"

router = APIRouter()


@router.get(ASK_ARCHIVE_PATH)
@require_login
def ask_archive_page(
    request: Request,
    q: str = Query("", max_length=4000, description="Question to put into the field; it is not sent by itself"),
    db: Session = Depends(get_db),
):
    """Render the page, in the interface the account chose. It is gone while the feature is off."""
    if not archive_questions_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    return templates.TemplateResponse(
        "ask_archive.html",
        {
            "request": request,
            "question": q.strip(),
            "ai_enabled": ai_enabled_for_owner(get_current_owner_id(request), db=db),
        },
    )
