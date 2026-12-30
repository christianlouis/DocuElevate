"""Account page for rules in one's own words, also opened from a letter to see why it was assigned."""

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.api.assignment_rules import explanation, overview
from app.models import FileRecord
from app.utils.assignment_rules import MAX_SENTENCE
from app.utils.user_scope import get_current_owner_id, get_file_role
from app.views.base import APIRouter, Depends, get_db, require_login, templates

router = APIRouter()


@router.get("/account/rules", include_in_schema=False)
@require_login
def rules_page(request: Request, letter: int | None = None, db: Session = Depends(get_db)) -> HTMLResponse:
    """Render the rules; with *letter* also why that letter of the signed-in person is where it is."""
    owner_id = get_current_owner_id(request)
    if not owner_id:
        raise HTTPException(status_code=404, detail="Not found")
    about = None
    if letter is not None:
        record = db.get(FileRecord, letter)
        if record is None or record.owner_id != owner_id or get_file_role(record, owner_id, db) != "owner":
            raise HTTPException(status_code=404, detail="File not found")
        title = str(record.document_title or record.original_filename or "")
        about = {"id": letter, "title": title, **explanation(db, owner_id, record)}
    return templates.TemplateResponse(
        "account/rules.html",
        {"request": request, "state": {**overview(db, owner_id), "letter": about}, "max_sentence": MAX_SENTENCE},
    )
