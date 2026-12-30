"""Who signed a document electronically. Reading it needs access to the document, a new check the right to edit it."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.files import _editable_file
from app.auth import require_login
from app.database import get_db
from app.models import FileRecord
from app.services.document_signatures import report_of
from app.tasks.signed_letters import read_signatures
from app.utils.i18n import detect_language, translate
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/files/{file_id}/signatures", tags=["files"])
DbSession = Annotated[Session, Depends(get_db)]


@router.get("", summary="Electronic signatures of a document")
@require_login
def get_signatures(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Return ``signatures``: the level of the weakest one and every signer, or null for a document without any.

    Levels: qualified, seal, likely (qualified by the time the file states), advanced, service, simple, unclear, changed.
    """
    record = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id == file_id).first()
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, translate("metadata.not_found", detect_language(request)))
    return {"signatures": report_of(record)}


@router.post("/check", summary="Check the signatures again", status_code=status.HTTP_202_ACCEPTED)
@require_login
def check_signatures(request: Request, file_id: int, db: DbSession) -> dict[str, str]:
    """Read the signatures and ask the trusted lists of the European Union once more, in the background."""
    record = _editable_file(request, file_id, db)
    db.rollback()  # nothing is changed here; the lock must not wait for the queue
    read_signatures.delay(int(record.id))
    return {"status": "queued"}
