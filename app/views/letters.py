"""Pages for printed letters: the access with the list of letters, and the form that sends one document."""

from datetime import date, timedelta

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.api.letters import own_document
from app.database import get_db
from app.services import address_check, letter_requests
from app.services.letter_layout import LOOKS, look_of
from app.services.letter_looks import own_looks
from app.services.letters import account_of
from app.services.matters import WAIT_DAYS
from app.services.reply_drafts import recipient_for_letter
from app.utils.i18n import detect_language, translate
from app.utils.signed_pdf import is_signed
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, require_login, templates

router = APIRouter()


@router.get("/account/letters", include_in_schema=False)
@require_login
def letters_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Render the senders, the access and the list; their contents come from ``/api/letters``."""
    language = detect_language(request)
    known = [(translate(f"look.template_{name}", language), look_of({"template": name})) for name in LOOKS["templates"]]
    own = [(one["name"], one["look"]) for one in own_looks(db, get_current_owner_id(request) or "default")]
    looks = [{"label": label, "look": look} for label, look in own + known]
    return templates.TemplateResponse("account/letters.html", {"request": request, "sender_looks": looks})


@router.get("/account/addresses", include_in_schema=False)
@require_login
def addresses_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Render the address book; its entries come from ``/api/letters/addresses``."""
    owner = get_current_owner_id(request) or "default"
    context = {
        "request": request,
        "check_available": address_check.available(),
        "check_enabled": address_check.enabled(db, owner),
    }
    return templates.TemplateResponse("account/addresses.html", context)


@router.get("/files/{file_id}/letter", include_in_schema=False)
@require_login
def letter_form_page(request: Request, file_id: int, db: Session = Depends(get_db)) -> HTMLResponse:
    """Render the form that sends one document as a letter."""
    record = own_document(request, db, file_id)
    owner = get_current_owner_id(request) or "default"
    account = account_of(db, owner)
    today = date.today()
    context = {
        "request": request,
        "file": record,
        "title": record.document_title or record.original_filename,
        "connected": account is not None,
        "live": bool(account and account.live),
        # A letter written here has the address in the right place already.
        "written_to": recipient_for_letter(db, owner, file_id),
        # How an assistant wants its letter to go out; the person sees preview and price right away.
        "wish": letter_requests.wish_for_file(db, owner, file_id),
        "address_check": address_check.enabled(db, owner),
        # On paper an electronic signature is gone.
        "signed": is_signed(record.processed_file_path) or is_signed(record.original_file_path),
        "today": today.isoformat(),
        "wait_until": (today + timedelta(days=WAIT_DAYS)).isoformat(),
    }
    return templates.TemplateResponse("letter_form.html", context)
