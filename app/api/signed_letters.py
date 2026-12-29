"""The electronically signed version of an own letter (#2068). Only its author can add, see or remove it."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, File, HTTPException, Request, UploadFile, status
from sqlalchemy.orm import Session

from app.api.reply_drafts import DbSession, author, own_draft
from app.auth import require_login
from app.models import FileRecord, LetterDraft
from app.services import signed_letter as service
from app.services.letter_pdf import MAX_BYTES
from app.tasks import signed_letters as tasks
from app.utils.i18n import detect_language, translate

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/reply-drafts/{draft_id}/signed", tags=["letters"])


def _filed(request: Request, db: Session, draft_id: int) -> tuple[LetterDraft, FileRecord]:
    """Return the letter and its document, locked, so that two uploads do not cross."""
    draft = own_draft(request, db, draft_id)
    record = (
        db.query(FileRecord)
        .filter(FileRecord.id == draft.filed_file_id, FileRecord.deleted_at.is_(None))
        .with_for_update()
        .first()
        if draft.filed_file_id
        else None
    )
    if record is None or record.owner_id not in (None, author(request)) or record.legal_hold:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    return draft, record


def _refused(request: Request, exc: service.SignedLetterError) -> HTTPException:
    text = translate(f"signed.error_{exc.key}", detect_language(request))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, text)


def _finish(db: Session, draft: LetterDraft, record: FileRecord) -> dict[str, Any]:
    db.commit()
    try:
        tasks.start(int(draft.id), int(record.id))
    except Exception as exc:  # noqa: BLE001 - the signed file is stored; only the look-up has to be repeated
        logger.warning("Could not queue the work on a signed letter (%s)", type(exc).__name__)
    return {"signed": service.report_of(draft)}


@router.get("", summary="Who signed a letter")
@require_login
def get_signed(request: Request, draft_id: int, db: DbSession) -> dict[str, Any]:
    """Return the signers with ``issuer_state``: pending, qualified, seal, other, expired or unchecked."""
    return {"signed": service.report_of(own_draft(request, db, draft_id))}


@router.put("", summary="Upload the signed version of a filed letter")
@require_login
def put_signed(request: Request, draft_id: int, db: DbSession, file: Annotated[UploadFile, File()]) -> dict[str, Any]:
    """Take the letter back after it was signed elsewhere. It is stored byte for byte."""
    draft, record = _filed(request, db, draft_id)
    try:
        service.take(draft, record, file.file.read(MAX_BYTES + 1))
    except service.SignedLetterError as exc:
        raise _refused(request, exc) from exc
    return _finish(db, draft, record)


@router.post("/check", summary="Look the issuers up again")
@require_login
def check_signed(request: Request, draft_id: int, db: DbSession) -> dict[str, Any]:
    """Ask the trusted lists of the European Union once more."""
    draft, record = _filed(request, db, draft_id)
    if draft.signed_report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No signed version")
    return _finish(db, draft, record)


@router.delete("", summary="Remove the signed version")
@require_login
def delete_signed(request: Request, draft_id: int, db: DbSession) -> dict[str, Any]:
    """Put the letter without the signature back."""
    draft, record = _filed(request, db, draft_id)
    if draft.signed_report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No signed version")
    try:
        service.take_back(draft, record)
    except service.SignedLetterError as exc:
        raise _refused(request, exc) from exc
    return _finish(db, draft, record)
