"""Send one document to somebody: by e-mail, or as a link made at the person's own storage.

Only the owner can do either. What belongs to level E never leaves this way.
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.shared_links import _resolve_file_path, new_link, share_url, shared_name, viewable_type
from app.auth import get_current_user, require_login
from app.database import get_db
from app.models import FileRecord, SentMail, SharedLink, StorageLink
from app.services import document_mail, storage_links
from app.services.document_mail import FAILED, SENDING, SENT, UNCLEAR, MailRefused, MailUnclear, Sender
from app.services.storage_links import LinkRefused
from app.utils.audit_service import record_event_from_request
from app.utils.features import feature_enabled, require_feature
from app.utils.i18n import detect_language, format_date, translate
from app.utils.protection import LEVEL_E
from app.utils.token_scopes import is_limited_token
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, get_file_role

logger = logging.getLogger(__name__)
router = APIRouter(tags=["send"])
DbSession = Annotated[Session, Depends(get_db)]

#: How long a link may work, in days. ``None`` means until the person ends it.
Days = Annotated[int | None, Field(default=7, ge=1, le=365)]


class MailBody(BaseModel):
    """One mail with a document."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, str_strip_whitespace=True)

    request_id: str = Field(pattern=r"^[A-Za-z0-9-]{16,64}$", description="New for each mail; a repeat sends nothing")
    sender: str = Field(max_length=40, description="Key of one of the senders on the page")
    recipients: list[str] = Field(min_length=1, max_length=document_mail.MAX_RECIPIENTS)
    subject: str = Field(min_length=1, max_length=200)
    message: str = Field(default="", max_length=10_000)
    way: Literal["attachment", "link", "storage"] = "attachment"
    integration_id: int | None = Field(default=None, description="Which storage makes the link, for way = storage")
    days: Days = 7
    password: SecretStr | None = Field(default=None, max_length=128, description="Only for way = link")

    @field_validator("recipients")
    @classmethod
    def _addresses(cls, value: list[str]) -> list[str]:
        found = list(dict.fromkeys(one.strip() for one in value))
        if not all(len(one) <= 254 and document_mail.is_address(one) for one in found):
            raise ValueError("Not an e-mail address")
        return found

    @field_validator("subject")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Only one line of text")
        return value


class StorageLinkBody(BaseModel):
    """A link to the copy at one storage."""

    model_config = ConfigDict(extra="forbid")

    integration_id: int
    days: Days = 7


def _owner(request: Request) -> str:
    if is_limited_token(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Sending a document needs a full sign-in")
    return get_current_owner_id(request) or "default"


def own_document(request: Request, db: Session, file_id: int) -> FileRecord:
    """Return the document, or raise 404 for a stranger, 403 for a reader and 409 for level E."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    role = get_file_role(record, get_current_owner_id(request), db) if record else None
    if record is None or role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if role != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner can send a document")
    if record.protection_level == LEVEL_E:
        raise HTTPException(status.HTTP_409_CONFLICT, translate("protection.locked", detect_language(request)))
    return record


def _error(request: Request, key: str, **params: Any) -> HTTPException:
    code = status.HTTP_502_BAD_GATEWAY if key in ("unreachable", "storage_failed") else status.HTTP_409_CONFLICT
    return HTTPException(code, translate(f"send.error_{key}", detect_language(request), **params))


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def _mail_view(mail: SentMail, request: Request) -> dict[str, Any]:
    # A process that died in between leaves "sending"; nobody can say what happened to that mail.
    state = UNCLEAR if mail.status == SENDING else mail.status
    problem = f"send.error_{mail.error}" if mail.error else None
    return {
        "id": mail.id,
        "recipients": json.loads(str(mail.recipients)),
        "subject": mail.subject,
        "sender": mail.sender,
        "status": state,
        "error": translate(problem, detect_language(request), count=document_mail.SERVER_LIMIT) if problem else None,
        "sent_at": _iso(mail.created_at),  # type: ignore[arg-type]
    }


def _storage_view(db: Session, link: StorageLink) -> dict[str, Any]:
    return {
        "id": link.id,
        "file_id": link.file_id,
        "title": link.title,
        "storage": link.label,
        "url": link.url,
        "expires_at": _iso(link.expires_at),  # type: ignore[arg-type]
        "created_at": _iso(link.created_at),  # type: ignore[arg-type]
        "reachable": storage_links.reachable(db, link),
    }


def _attachment(record: FileRecord) -> tuple[str, bytes, str]:
    path = _resolve_file_path(record)
    if path is None:
        raise MailRefused("file_missing")
    file = Path(path)
    if file.stat().st_size > document_mail.MAX_ATTACHMENT:
        raise MailRefused("too_large")
    kind = viewable_type(path) or str(record.mime_type or "")
    if (
        kind.count("/") != 1
        or not kind.isascii()
        or not kind.isprintable()
        or kind.startswith(("multipart", "message"))
    ):
        kind = "application/octet-stream"
    return shared_name(record, path), file.read_bytes(), kind


def _storage(request: Request, db: Session, record: FileRecord, integration_id: int | None) -> Any:
    found = next((one for one in storage_links.storages(db, record) if one.id == integration_id), None)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Storage not found")
    return found


def _with_link(request: Request, text: str, record: FileRecord, url: str, until: datetime | None) -> str:
    language = detect_language(request)
    lines = [text, "", f"{record.document_title or record.original_filename}:", url]
    if until:
        lines.append(translate("send.mail_until", language, date=format_date(until.date(), language)))
    return "\n".join(lines).strip() + "\n"


def _shared(db: Session, mail: SentMail, record: FileRecord, body: MailBody) -> SharedLink:
    password = body.password.get_secret_value() if body.password else None
    link = new_link(
        int(record.id),
        str(mail.owner_id),
        hours=body.days * 24 if body.days else None,
        label=str(record.document_title or "")[:255] or None,
        password=password or None,
    )
    db.add(link)
    db.flush()
    mail.shared_link_id = link.id
    db.commit()
    return link


def _send(
    request: Request, db: Session, mail: SentMail, record: FileRecord, sender: Sender, body: MailBody
) -> list[str]:
    """Put the mail together and hand it over. Returns the addresses the server refused."""
    owner = str(mail.owner_id)
    if sender.server:
        document_mail.check_limit(db, owner, 0)  # this mail is counted already
    text, attachment = body.message, None
    if body.way == "attachment":
        attachment = _attachment(record)
    elif body.way == "link":
        if _resolve_file_path(record) is None:
            raise MailRefused("file_missing")
        shared = _shared(db, mail, record, body)
        until = shared.expires_at
        text = _with_link(request, text, record, share_url(str(shared.token), request), until)  # type: ignore[arg-type]
    else:
        made = storage_links.make(db, record, _storage(request, db, record, body.integration_id), owner, days=body.days)
        url, until = (made, None) if isinstance(made, str) else (str(made.url), made.expires_at)  # type: ignore[assignment]
        text = _with_link(request, text, record, url, until)  # type: ignore[arg-type]
    person = document_mail.person_of(db, owner, get_current_user(request))
    return document_mail.deliver(
        sender, document_mail.build(sender, person, body.recipients, body.subject, text, attachment)
    )


def _failed(db: Session, mail: SentMail, key: str | None) -> None:
    """Note that nothing went out. A link that was only made for this mail ends."""
    db.rollback()
    mail.status, mail.error = FAILED, key  # type: ignore[assignment]
    if mail.shared_link_id:
        link = db.get(SharedLink, mail.shared_link_id)
        if link is not None:
            link.is_active = False  # type: ignore[assignment]
            link.revoked_at = datetime.now(timezone.utc)  # type: ignore[assignment]
    db.commit()


@router.post(
    "/files/{file_id}/send-mail",
    status_code=status.HTTP_201_CREATED,
    summary="Send a document by e-mail",
    dependencies=[Depends(require_feature("document_mail"))],
)
@require_login
def send_mail(request: Request, file_id: int, body: MailBody, db: DbSession) -> dict[str, Any]:
    """Send the document as an attachment or as a link. The same ``request_id`` never sends twice.

    ``status`` is ``sent``, or ``unclear`` when the mail server did not confirm it.
    """
    owner = _owner(request)
    record = own_document(request, db, file_id)
    if body.way != "attachment" and not feature_enabled("sharing"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    if body.way == "storage":
        _storage(request, db, record, body.integration_id)
    sender = next((one for one in document_mail.senders(db, owner) if one.key == body.sender), None)
    if sender is None:
        raise _error(request, "sender")
    mail = SentMail(
        owner_id=owner,
        file_id=file_id,
        request_id=body.request_id,
        recipients=json.dumps(body.recipients),
        subject=body.subject,
        sender=sender.address,
        via_server=sender.server,
        status=SENDING,
        created_at=datetime.now(timezone.utc),
    )
    db.add(mail)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        known = db.query(SentMail).filter_by(owner_id=owner, request_id=body.request_id).one()
        return {**_mail_view(known, request), "refused": []}
    refused: list[str] = []
    try:
        refused = _send(request, db, mail, record, sender, body)
        mail.status = SENT  # type: ignore[assignment]
        db.commit()
    except MailUnclear:
        mail.status = UNCLEAR  # type: ignore[assignment]
        db.commit()
    except (MailRefused, LinkRefused) as exc:
        _failed(db, mail, exc.key)
        raise _error(request, exc.key, **getattr(exc, "params", {})) from exc
    except Exception:
        _failed(db, mail, None)
        raise
    record_event_from_request(
        db,
        request,
        action="document.mail",
        resource_type="file",
        resource_id=str(file_id),
        details={"mail": mail.id, "status": mail.status, "way": body.way, "recipients": len(body.recipients)},
    )
    return {**_mail_view(mail, request), "refused": refused}


@router.get("/files/{file_id}/sending", summary="Mails and links of a document")
@require_login
def sending(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Return what the owner sent and which links still work."""
    owner = _owner(request)
    own_document(request, db, file_id)
    mails = (
        db.query(SentMail).filter_by(owner_id=owner, file_id=file_id).order_by(SentMail.id.desc()).limit(50).all()
        if feature_enabled("document_mail")
        else []
    )
    links: list[dict[str, Any]] = []
    at_storages: list[dict[str, Any]] = []
    if feature_enabled("sharing"):
        now = datetime.now(timezone.utc)
        rows = (
            db.query(SharedLink)
            .filter_by(owner_id=owner, file_id=file_id, is_active=True)
            .filter(SharedLink.expires_at.is_(None) | (SharedLink.expires_at > now))
            .order_by(SharedLink.id.desc())
        )
        links = [
            {
                "id": link.id,
                "url": share_url(str(link.token), request),
                "expires_at": _iso(link.expires_at),  # type: ignore[arg-type]
                "views": link.view_count,
                "max_views": link.max_views,
                "has_password": link.password_hash is not None,
            }
            for link in rows
            if link.max_views is None or link.view_count < link.max_views
        ]
        at_storages = [_storage_view(db, link) for link in storage_links.open_links(db, owner, file_id)]
    return {"mails": [_mail_view(mail, request) for mail in mails], "links": links, "storage_links": at_storages}


@router.post(
    "/files/{file_id}/storage-links",
    status_code=status.HTTP_201_CREATED,
    summary="Make a link at a storage",
    dependencies=[Depends(require_feature("sharing"))],
)
@require_login
def make_storage_link(request: Request, file_id: int, body: StorageLinkBody, db: DbSession) -> dict[str, Any]:
    """Make a public link to the copy at Dropbox, Google Drive, OneDrive or Nextcloud.

    ``existing`` is true when the storage had a public link to this file that DocuElevate did not make. It is
    returned as it is, and only the storage can end it.
    """
    owner = _owner(request)
    record = own_document(request, db, file_id)
    integration = _storage(request, db, record, body.integration_id)
    try:
        made = storage_links.make(db, record, integration, owner, days=body.days)
    except LinkRefused as exc:
        raise _error(request, exc.key) from exc
    record_event_from_request(
        db,
        request,
        action="document.storage_link",
        resource_type="file",
        resource_id=str(file_id),
        details={"integration": body.integration_id, "existing": isinstance(made, str)},
    )
    if isinstance(made, str):
        return {"url": made, "storage": integration.name, "existing": True}
    return {**_storage_view(db, made), "existing": False}


@router.get(
    "/storage-links", summary="Links at storages that still work", dependencies=[Depends(require_feature("sharing"))]
)
@require_login
def list_storage_links(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """Return the links this person made at storages, newest first."""
    return [_storage_view(db, link) for link in storage_links.open_links(db, _owner(request))]


@router.delete(
    "/storage-links/{link_id}", summary="End a link at a storage", dependencies=[Depends(require_feature("sharing"))]
)
@require_login
def end_storage_link(request: Request, link_id: int, db: DbSession) -> dict[str, bool]:
    """End the link. When DocuElevate has no access to the storage any more, it only leaves the list."""
    link = db.query(StorageLink).filter_by(id=link_id, owner_id=_owner(request), ended_at=None).one_or_none()
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Link not found")
    file_id, known = link.file_id, storage_links.reachable(db, link)
    if known and not storage_links.end(db, link):
        raise _error(request, "not_ended")
    if not known:
        link.ended_at = datetime.now(timezone.utc)  # type: ignore[assignment]
        db.commit()
    record_event_from_request(
        db,
        request,
        action="document.storage_link_ended",
        resource_type="file",
        resource_id=str(file_id),
        details={"link": link_id, "at_storage": known},
    )
    return {"ended": known}
