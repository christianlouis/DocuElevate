"""The owner's side of the emergency folder (#1543). Trusted people use the pages of ``app.views.emergency_folder``."""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from limits import parse
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.middleware.rate_limit import _get_auth_limiter
from app.models import EmergencyContact, EmergencyDocument, FileRecord
from app.services import emergency_folder as folder
from app.utils.audit_service import record_event_from_request
from app.utils.features import require_feature
from app.utils.file_labels import document_list_labels
from app.utils.i18n import detect_language, translate
from app.utils.start_page import own_files
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/emergency-folder", tags=["emergency-folder"], dependencies=[Depends(require_feature("emergency_folder"))]
)
DbSession = Annotated[Session, Depends(get_db)]

#: Mails to addresses the user types in, per user.
_MAIL_LIMIT = parse("10/hour")
_SUGGESTIONS = 10


class FolderSettings(BaseModel):
    """Waiting period in days and the note for the trusted people."""

    wait_days: int
    note: str = Field(default="", max_length=folder.MAX_NOTE)


class NewContact(BaseModel):
    """A trusted person."""

    name: str = Field(min_length=1, max_length=folder.MAX_NAME)
    email: str = Field(min_length=3, max_length=320)


def _owner(request: Request) -> str:
    owner_id = get_current_owner_id(request)
    if not owner_id and settings.multi_user_enabled:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return owner_id or folder.SINGLE_USER


def _refused(request: Request, code: str) -> HTTPException:
    return HTTPException(status_code=409, detail=translate(f"emergency.error_{code}", detect_language(request)))


def _limit_mails(request: Request, owner_id: str) -> None:
    if not settings.rate_limiting_enabled:
        return
    try:
        allowed = _get_auth_limiter().hit(_MAIL_LIMIT, "emergency-mail", owner_id)
    except Exception as exc:  # noqa: BLE001 - like the other limits: open when the backend is down
        logger.warning("Emergency mail limit check failed (allowing request): %s", type(exc).__name__)
        return
    if not allowed:
        detail = translate("emergency.error_too_many", detect_language(request))
        raise HTTPException(status_code=429, detail=detail, headers={"Retry-After": "3600"})


def _contact(db: Session, owner_id: str, contact_id: int) -> EmergencyContact:
    found = db.query(EmergencyContact).filter_by(id=contact_id, owner_id=owner_id).first()
    if found is None:
        raise HTTPException(status_code=404, detail="Not found")
    return found


def _own_file(request: Request, db: Session, file_id: int) -> FileRecord:
    record = (
        own_files(db.query(FileRecord), request, get_current_owner_id(request)).filter(FileRecord.id == file_id).first()
    )
    if record is None:
        raise HTTPException(status_code=404, detail="Not found")
    return record


def _document(file_id: int, record: FileRecord) -> dict[str, Any]:
    labels = document_list_labels(record)
    return {"file_id": file_id, "open_id": record.id, "title": labels["title"], "sender": labels["sender"]}


def _state(request: Request, db: Session, owner_id: str) -> dict[str, Any]:
    locale = detect_language(request)
    contacts = db.query(EmergencyContact).filter_by(owner_id=owner_id).order_by(EmergencyContact.id).all()
    return {
        "wait_days": folder.wait_days(db, owner_id),
        "note": folder.note(db, owner_id),
        "mail_ready": folder.can_tell_owner(db, owner_id),
        "documents": [_document(file_id, record) for file_id, record in folder.documents(db, owner_id)],
        "contacts": [
            {
                "id": one.id,
                "name": one.name,
                "email": one.email,
                "status": one.status,
                "text": translate(
                    f"emergency.state_{one.status}",
                    locale,
                    date=folder.when(one.opens_at, locale),
                    until=folder.when(one.closes_at, locale),
                ),
                "viewed": translate("emergency.viewed", locale, date=folder.when(one.viewed_at, locale))
                if one.viewed_at
                else "",
            }
            for one in contacts
        ],
    }


@router.get("")
@require_login
def get_folder(request: Request, db: DbSession) -> dict[str, Any]:
    """Return documents, trusted people, waiting period and note."""
    return _state(request, db, _owner(request))


@router.put("")
@require_login
def save_folder(request: Request, body: FolderSettings, db: DbSession) -> dict[str, Any]:
    """Change waiting period and note. A request that is already waiting keeps its date."""
    owner_id = _owner(request)
    try:
        folder.save_settings(db, owner_id, days=body.wait_days, text=body.note)
    except folder.EmergencyError as exc:
        raise _refused(request, str(exc)) from None
    return _state(request, db, owner_id)


@router.get("/candidates")
@require_login
def find_documents(
    request: Request, db: DbSession, q: Annotated[str, Query(min_length=2, max_length=100)]
) -> dict[str, Any]:
    """Find own documents by title or file name that can be added."""
    owner_id = _owner(request)
    inside = db.query(EmergencyDocument.file_id).filter(EmergencyDocument.owner_id == owner_id)
    query = own_files(db.query(FileRecord), request, get_current_owner_id(request)).filter(
        FileRecord.superseded_by_id.is_(None), FileRecord.is_duplicate.is_(False), FileRecord.id.notin_(inside)
    )
    for word in q.split():
        query = query.filter(
            or_(
                FileRecord.document_title.icontains(word, autoescape=True),
                FileRecord.original_filename.icontains(word, autoescape=True),
            )
        )
    rows = query.order_by(FileRecord.id.desc()).limit(_SUGGESTIONS).all()
    return {"documents": [{**_document(int(r.id), r), "locked": bool(folder.refusal(r))} for r in rows]}


@router.get("/documents/{file_id}")
@require_login
def document_state(request: Request, file_id: int, db: DbSession) -> dict[str, bool]:
    """Return whether a document is in the folder."""
    record = _own_file(request, db, file_id)
    row = db.query(EmergencyDocument.id).filter_by(owner_id=_owner(request), file_id=record.id).first()
    return {"inside": row is not None}


@router.put("/documents/{file_id}")
@require_login
def add_document(request: Request, file_id: int, db: DbSession) -> dict[str, bool]:
    """Put one of the user's own documents into the folder."""
    record = _own_file(request, db, file_id)
    try:
        folder.add_document(db, _owner(request), record)
    except folder.EmergencyError as exc:
        raise _refused(request, str(exc)) from None
    record_event_from_request(
        db, request, action="emergency_document_added", resource_type="document", resource_id=str(file_id)
    )
    return {"inside": True}


@router.delete("/documents/{file_id}")
@require_login
def remove_document(request: Request, file_id: int, db: DbSession) -> dict[str, bool]:
    """Take a document out of the folder. The document itself stays."""
    if folder.remove_document(db, _owner(request), file_id):
        record_event_from_request(
            db, request, action="emergency_document_removed", resource_type="document", resource_id=str(file_id)
        )
    return {"inside": False}


def _audit(request: Request, db: Session, action: str, contact_id: int) -> None:
    record_event_from_request(
        db, request, action=action, resource_type="emergency_contact", resource_id=str(contact_id)
    )


@router.post("/contacts", status_code=status.HTTP_201_CREATED)
@require_login
def add_contact(request: Request, body: NewContact, db: DbSession) -> dict[str, Any]:
    """Name a trusted person; they get a mail with their link."""
    owner_id = _owner(request)
    _limit_mails(request, owner_id)
    try:
        contact = folder.add_contact(db, owner_id, body.name, body.email)
    except folder.EmergencyError as exc:
        raise _refused(request, str(exc)) from None
    _audit(request, db, "emergency_contact_added", int(contact.id))
    return _state(request, db, owner_id)


@router.post("/contacts/{contact_id}/{action}")
@require_login
def change_contact(request: Request, contact_id: int, action: str, db: DbSession) -> dict[str, Any]:
    """``refuse`` a request or close the folder, ``open`` it at once, or ``resend`` the lasting link."""
    owner_id = _owner(request)
    contact = _contact(db, owner_id, contact_id)
    if action == "refuse":
        done = folder.refuse_on_page(db, contact, owner_id)
    elif action == "open":
        done = folder.open_folder(db, contact, actor=owner_id)
    elif action == "resend":
        _limit_mails(request, owner_id)
        try:
            folder.send_invitation(db, contact)
        except folder.EmergencyError as exc:
            raise _refused(request, str(exc)) from None
        done = True
    else:
        raise HTTPException(status_code=404, detail="Not found")
    if not done:
        raise _refused(request, "changed")
    _audit(request, db, f"emergency_{action}", contact_id)
    return _state(request, db, owner_id)


@router.delete("/contacts/{contact_id}")
@require_login
def remove_contact(request: Request, contact_id: int, db: DbSession) -> dict[str, Any]:
    """Remove a trusted person; their links stop working at once."""
    owner_id = _owner(request)
    folder.remove_contact(db, _contact(db, owner_id, contact_id), owner_id)
    _audit(request, db, "emergency_contact_removed", contact_id)
    return _state(request, db, owner_id)
