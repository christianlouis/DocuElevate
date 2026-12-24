"""Pages of the emergency folder (#1543): the owner's settings page and the pages behind the trusted person's links.

The public pages create no session. Opening one never changes anything, because mail programs open links on their own.
"""

from __future__ import annotations

import datetime as dt
import logging
import mimetypes
from typing import Any

from fastapi import Depends, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.api.shared_links import _resolve_file_path
from app.middleware.audit_log import get_client_ip
from app.middleware.rate_limit import require_answer_link_rate_limit
from app.models import EmergencyContact
from app.services import emergency_folder as folder
from app.utils import answer_links
from app.utils.audit_service import record_event
from app.utils.branding import show_look_of
from app.utils.features import require_feature
from app.utils.file_labels import document_list_labels
from app.utils.i18n import detect_language, translate
from app.utils.log_masking import install_access_log_filter
from app.utils.notification_plan import language_of
from app.views.base import APIRouter, get_db, require_login, settings, templates

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_feature("emergency_folder"))])
public_router = APIRouter(
    dependencies=[Depends(require_feature("emergency_folder")), Depends(require_answer_link_rate_limit)]
)
install_access_log_filter()

_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}
#: Shown in the browser. Everything else is offered as a download, so that nothing in a document can run here.
_INLINE = frozenset({"application/pdf", "image/jpeg", "image/png"})


@router.get("/account/emergency-folder", include_in_schema=False)
@require_login
def emergency_folder_page(request: Request) -> HTMLResponse:
    """Render the owner's page; state and actions come from ``/api/emergency-folder``."""
    return templates.TemplateResponse(
        "account/emergency_folder.html",
        {
            "request": request,
            "wait_choices": folder.WAIT_CHOICES,
            "open_days": folder.OPEN_DAYS,
            "max_note": folder.MAX_NOTE,
        },
    )


def _page(request: Request, state: str, locale: str, status_code: int = 200, **context: Any) -> Any:
    return templates.TemplateResponse(
        "emergency_access.html",
        {
            "request": request,
            "app_version": settings.version,
            "state": state,
            "current_locale": locale,
            "_": lambda key, **kwargs: translate(key, locale, **kwargs),
            **context,
        },
        status_code=status_code,
        headers=_HEADERS,
    )


def _closed(request: Request) -> Any:
    """The same answer for every link that cannot be used, so nothing about a secret leaks."""
    return _page(request, "closed", detect_language(request), 404)


def _audit(db: Session, request: Request, action: str, contact: EmergencyContact, **details: Any) -> None:
    record_event(
        db,
        action=action,
        user=str(contact.owner_id),
        resource_type="emergency_contact",
        resource_id=str(contact.id),
        ip_address=get_client_ip(request),
        details={"by": "trusted person", **details},
    )


def _status_page(request: Request, db: Session, token: str, contact: EmergencyContact, status_code: int = 200) -> Any:
    """What the lasting link shows: how it stands, and the one button that fits. Never a document."""
    owner_id = str(contact.owner_id)
    locale = language_of(db, owner_id)
    show_look_of(request, owner_id)
    can_ask = folder.may_ask(contact)
    again = contact.refused_at and folder._utc(contact.refused_at) + dt.timedelta(hours=folder.ASK_AGAIN_HOURS)
    return _page(
        request,
        "ask" if can_ask else str(contact.status),
        locale,
        status_code,
        token=token,
        proof=answer_links.csrf_proof(token),
        owner=folder.owner_name(db, owner_id),
        days=folder.wait_days(db, owner_id),
        date=folder.when(contact.opens_at, locale),
        until=folder.when(contact.closes_at, locale),
        again=folder.when(again or None, locale),
        email=contact.email,
        can_resend=folder.may_resend(contact),
    )


@public_router.get("/emergency/{token}", include_in_schema=False)
@public_router.get("/emergency/{token}/", include_in_schema=False)
def show(token: str, request: Request, db: Session = Depends(get_db)) -> Any:
    """Show how the request stands, or the documents when this is the link to the open folder."""
    found = folder.find(db, token)
    if found is None:
        return _closed(request)
    contact, shows_documents = found
    if not shows_documents:
        return _status_page(request, db, token, contact)
    if contact.viewed_at is None:
        contact.viewed_at = dt.datetime.now(dt.timezone.utc)
        db.commit()
        _audit(db, request, "emergency_folder_viewed", contact)
    owner_id = str(contact.owner_id)
    locale = language_of(db, owner_id)
    show_look_of(request, owner_id)
    papers = []
    for file_id, record in folder.documents(db, owner_id):
        labels = document_list_labels(record)
        papers.append({"id": file_id, "title": labels["title"], "sender": labels["sender"]})
    return _page(
        request,
        "documents",
        locale,
        token=token,
        owner=folder.owner_name(db, owner_id),
        note=folder.note(db, owner_id),
        until=folder.when(contact.closes_at, locale),
        papers=papers,
    )


@public_router.get("/emergency/{token}/files/{file_id}", include_in_schema=False)
def show_file(token: str, file_id: int, request: Request, download: bool = False, db: Session = Depends(get_db)) -> Any:
    """Send one document of the open folder."""
    found = folder.find(db, token)
    if found is None or not found[1]:
        return _closed(request)
    contact = found[0]
    record = next((one for key, one in folder.documents(db, str(contact.owner_id)) if key == file_id), None)
    path = _resolve_file_path(record) if record is not None else None
    if record is None or path is None:
        return _closed(request)
    _audit(db, request, "emergency_document_opened", contact, file_id=int(record.id))
    media_type = mimetypes.guess_type(path)[0] or str(record.mime_type or "application/octet-stream")
    shown = media_type in _INLINE and not download
    return FileResponse(
        path,
        media_type=media_type,
        filename=str(record.original_filename or "document")
        if not path.lower().endswith(".pdf")
        else f"{str(record.original_filename or 'document').rsplit('.', 1)[0]}.pdf",
        content_disposition_type="inline" if shown else "attachment",
        headers={**_HEADERS, "X-Content-Type-Options": "nosniff"},
    )


def _act(token: str, request: Request, csrf_token: str, db: Session, action: str) -> Any:
    found = folder.find(db, token)
    if found is None or found[1]:
        return _closed(request)
    contact = found[0]
    if not answer_links.is_csrf_proof(token, csrf_token):
        logger.warning("[SECURITY] CSRF_VALIDATION_FAILED on an emergency link")
        return _status_page(request, db, token, contact, 403)
    if action == "ask":
        done = folder.ask(db, contact)
    elif action == "withdraw":
        done = folder.withdraw(db, contact)
    else:
        done = folder.may_resend(contact) and folder.send_access(db, contact)
    if done:
        _audit(db, request, f"emergency_{action}", contact)
    # Relative to /emergency/<token>/<action>: back to the page of this link, without a value from the request.
    return RedirectResponse("./", status_code=303, headers=_HEADERS)


@public_router.post("/emergency/{token}/ask", include_in_schema=False)
def ask(token: str, request: Request, csrf_token: str = Form("", max_length=128), db: Session = Depends(get_db)) -> Any:
    """Ask for the folder; the owner is told at once."""
    return _act(token, request, csrf_token, db, "ask")


@public_router.post("/emergency/{token}/withdraw", include_in_schema=False)
def withdraw(
    token: str, request: Request, csrf_token: str = Form("", max_length=128), db: Session = Depends(get_db)
) -> Any:
    """Take the request back."""
    return _act(token, request, csrf_token, db, "withdraw")


@public_router.post("/emergency/{token}/resend", include_in_schema=False)
def resend(
    token: str, request: Request, csrf_token: str = Form("", max_length=128), db: Session = Depends(get_db)
) -> Any:
    """Send the link to the open folder again, to the same address."""
    return _act(token, request, csrf_token, db, "resend")
