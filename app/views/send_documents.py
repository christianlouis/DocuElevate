"""The page that sends one document to somebody: by e-mail, or as a link."""

import uuid

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.api.send_documents import own_document
from app.api.shared_links import _resolve_file_path
from app.auth import get_current_user
from app.database import get_db
from app.services import document_mail, storage_links
from app.utils.features import feature_enabled, sending_enabled
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, require_login, templates

router = APIRouter()

#: Above this size many mailboxes refuse a mail, so the page suggests a link.
_LARGE = 7 * 1024 * 1024


@router.get("/files/{file_id}/send", include_in_schema=False)
@require_login
def send_page(request: Request, file_id: int, db: Session = Depends(get_db)) -> HTMLResponse:
    """Render the page. What was sent and which links work comes from ``/api/files/{id}/sending``."""
    if not sending_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    record = own_document(request, db, file_id)
    owner = get_current_owner_id(request) or "default"
    mail, sharing = feature_enabled("document_mail"), feature_enabled("sharing")
    name, address = document_mail.person_of(db, owner, get_current_user(request))
    path = _resolve_file_path(record)
    earlier = document_mail.earlier_recipients(db, owner, 8) if mail else []
    size = int(record.file_size or 0)
    context = {
        "request": request,
        "file": record,
        "title": record.document_title or record.original_filename,
        "mail": mail,
        "sharing": sharing,
        "senders": document_mail.senders(db, owner) if mail else [],
        "name": name,
        "own_address": address,
        "earlier": [one for one in earlier if one != address],
        "storages": storage_links.storages(db, record) if sharing else [],
        "has_file": path is not None,
        "attachable": size <= document_mail.MAX_ATTACHMENT,
        "large": size > _LARGE,
        "max_recipients": document_mail.MAX_RECIPIENTS,
        "request_id": str(uuid.uuid4()),
    }
    return templates.TemplateResponse("send_document.html", context)
