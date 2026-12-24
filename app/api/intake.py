"""Authenticated, idempotent machine-to-machine document intake."""

import hmac
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.middleware.upload_rate_limit import require_upload_rate_limit
from app.models import DocumentIntake
from app.services.account_deletion import DeletionBlocked, assert_account_active
from app.tasks.convert_to_pdf import convert_to_pdf
from app.tasks.process_document import process_document
from app.utils.allowed_types import ALLOWED_EXTENSIONS, ALLOWED_MIME_TYPES, require_upload_conversion
from app.utils.einvoice_pdf import invoice_xml_from_file, is_xml
from app.utils.filename_utils import sanitize_filename
from app.utils.user_scope import get_current_owner_id
from app.utils.workdir_capacity import ensure_intake_capacity

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/intake", tags=["document-intake"])
DbSession = Annotated[Session, Depends(get_db)]


def _authenticate_intake(request: Request, shared_secret: str | None) -> tuple[str, str | None]:
    """Return durable principal and optional FileRecord owner identifiers."""
    owner_id = get_current_owner_id(request)
    if owner_id:
        return owner_id, owner_id if settings.multi_user_enabled else None

    configured = settings.document_intake_shared_secret
    if configured and shared_secret and hmac.compare_digest(configured, shared_secret):
        principal = settings.document_intake_shared_owner_id
        return principal, principal if settings.multi_user_enabled else None

    if not settings.auth_enabled:
        return "single-user", None
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Document intake authentication required")


def _serialize_intake(intake: DocumentIntake, *, duplicate: bool = False) -> dict[str, Any]:
    return {
        "intake_id": intake.id,
        "idempotency_key": intake.idempotency_key,
        "source": intake.source,
        "filename": intake.original_filename,
        "state": intake.state,
        "task_id": intake.task_id,
        "duplicate": duplicate,
        "created_at": intake.created_at,
        "updated_at": intake.updated_at,
    }


async def _upload_chunks(file: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await file.read(64 * 1024):
        yield chunk


async def _save_chunks(chunks: AsyncIterator[bytes], target_path: str, expected_size: int | None) -> int:
    """Write *chunks* to *target_path*. The file appears there only when everything arrived."""
    temporary_path = f"{target_path}.part"
    written = 0
    try:
        with open(temporary_path, "wb") as output:
            async for chunk in chunks:
                written += len(chunk)
                if written > settings.max_upload_size:
                    raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="File too large")
                output.write(chunk)
        if expected_size is not None and written != expected_size:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The upload is incomplete")
        os.replace(temporary_path, target_path)
        return written
    finally:
        if os.path.exists(temporary_path):
            os.remove(temporary_path)


def _queue_document(
    path: str,
    filename: str,
    content_type: str | None,
    owner_id: str | None,
    *,
    index_only: bool = False,
    task_id: str | None = None,
) -> Any:
    extension = os.path.splitext(filename)[1].lower()
    if index_only:
        return process_document.apply_async(
            args=[path],
            kwargs={
                "original_filename": filename,
                "owner_id": owner_id,
                "index_only": True,
            },
            task_id=task_id,
        )
    if content_type == "application/pdf" or extension == ".pdf":
        return process_document.delay(path, original_filename=filename, owner_id=owner_id)
    return convert_to_pdf.delay(path, original_filename=filename, owner_id=owner_id)


async def accept_document(
    request: Request,
    db: Session,
    *,
    principal_id: str,
    owner_id: str | None,
    filename: str | None,
    content_type: str | None,
    chunks: AsyncIterator[bytes],
    source: str,
    idempotency_key: str,
    metadata_json: str | None = None,
    expected_size: int | None = None,
) -> tuple[DocumentIntake, bool]:
    """Store one document from any machine client atomically and queue the normal ingestion pipeline.

    Args:
        request: The request that brings the document; used for the language of messages.
        db: Database session.
        principal_id: Who sends it; idempotency keys are unique per principal.
        owner_id: Owner of the new document, ``None`` on a single-user installation.
        filename: Untrusted name given by the client.
        content_type: Untrusted type given by the client.
        chunks: The content. It is not read when the document was already accepted or is refused.
        source: Where it comes from, for the ledger.
        idempotency_key: The same key never creates a second document.
        metadata_json: Optional JSON object kept in the ledger.
        expected_size: Number of bytes announced by the client; a shorter or longer upload is thrown away.

    Returns:
        The ledger row and whether it existed before.
    """
    ensure_intake_capacity()
    if owner_id:
        try:
            assert_account_active(db, owner_id)
        except DeletionBlocked as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if settings.multi_user_enabled and owner_id:
        from app.utils.subscription import QuotaExceeded, check_upload_allowed, get_user_tier_id

        try:
            check_upload_allowed(db, owner_id, get_user_tier_id(db, owner_id))
        except QuotaExceeded as exc:
            raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)) from exc

    existing = (
        db.query(DocumentIntake)
        .filter(
            DocumentIntake.principal_id == principal_id,
            DocumentIntake.idempotency_key == idempotency_key,
        )
        .first()
    )
    if existing:
        return existing, True

    # Sanitize the complete untrusted filename so Windows-style separators
    # cannot bypass the sanitizer when the service runs on POSIX.
    safe_filename = sanitize_filename(filename or "document") or "document"
    require_upload_conversion(request, safe_filename, content_type)
    extension = os.path.splitext(safe_filename)[1].lower()
    mime_type = (content_type or "").split(";", 1)[0].strip().lower()
    supported_type = extension in ALLOWED_EXTENSIONS if extension else mime_type in ALLOWED_MIME_TYPES
    if not supported_type:
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="Unsupported document type")
    if metadata_json:
        try:
            parsed_metadata = json.loads(metadata_json)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="metadata_json is invalid"
            ) from exc
        if not isinstance(parsed_metadata, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="metadata_json must be an object"
            )

    intake = DocumentIntake(
        principal_id=principal_id,
        idempotency_key=idempotency_key,
        source=source,
        original_filename=safe_filename,
        metadata_json=metadata_json,
    )
    db.add(intake)
    try:
        db.commit()
        db.refresh(intake)
    except IntegrityError:
        db.rollback()
        existing = (
            db.query(DocumentIntake)
            .filter(
                DocumentIntake.principal_id == principal_id,
                DocumentIntake.idempotency_key == idempotency_key,
            )
            .one()
        )
        return existing, True

    # Only our own spelling of a known extension reaches the file system, never text from the request.
    stored_extension = next((known for known in ALLOWED_EXTENSIONS if known == extension), "")
    target_name = f"intake_{intake.id}_{uuid.uuid4().hex}{stored_extension}"
    target_path = os.path.join(settings.workdir, target_name)
    try:
        await _save_chunks(chunks, target_path, expected_size)
        if is_xml(safe_filename, mime_type) and invoice_xml_from_file(target_path) is None:
            # Plain XML is accepted only when it is an e-invoice (#1559).
            raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="Unsupported document type")
        task = _queue_document(target_path, safe_filename, mime_type, owner_id)
        intake.local_path = target_path
        intake.task_id = task.id
        intake.state = "queued"
        db.commit()
        db.refresh(intake)
        logger.info("Document intake %s queued task %s from %s", intake.id, task.id, source)
        return intake, False
    except Exception as exc:
        if os.path.exists(target_path):
            os.remove(target_path)
        intake.state = "failed"
        intake.error = type(exc).__name__
        db.commit()
        raise


@router.post("/documents", status_code=status.HTTP_202_ACCEPTED)
async def intake_document(
    request: Request,
    db: DbSession,
    file: UploadFile = File(...),
    source: str = Form(..., min_length=1, max_length=100),
    idempotency_key: str = Form(..., min_length=8, max_length=255),
    metadata_json: str | None = Form(default=None),
    x_docuelevate_intake_secret: str | None = Header(default=None),
    _rate_ok: None = Depends(require_upload_rate_limit),
) -> dict[str, Any]:
    """Store a document atomically and queue the normal ingestion pipeline."""
    principal_id, owner_id = _authenticate_intake(request, x_docuelevate_intake_secret)
    intake, duplicate = await accept_document(
        request,
        db,
        principal_id=principal_id,
        owner_id=owner_id,
        filename=file.filename,
        content_type=file.content_type,
        chunks=_upload_chunks(file),
        source=source,
        idempotency_key=idempotency_key,
        metadata_json=metadata_json,
    )
    return _serialize_intake(intake, duplicate=duplicate)


@router.get("/documents/{intake_id}")
def get_intake_status(
    intake_id: int,
    request: Request,
    db: DbSession,
    x_docuelevate_intake_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    principal_id, _owner_id = _authenticate_intake(request, x_docuelevate_intake_secret)
    intake = (
        db.query(DocumentIntake)
        .filter(DocumentIntake.id == intake_id, DocumentIntake.principal_id == principal_id)
        .first()
    )
    if not intake:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Intake not found")
    return _serialize_intake(intake)
