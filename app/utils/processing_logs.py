"""Visibility of processing history on document pages and log endpoints."""

from fastapi import Request
from sqlalchemy import false, or_
from sqlalchemy.orm import Query, Session
from sqlalchemy.sql import Select

from app.config import settings
from app.models import FileRecord, ProcessingLog
from app.utils.user_scope import apply_owner_filter, get_current_owner_id

PASSWORD_LOG_STEPS = ("pdf_password_match", "pdf_password_miss", "pdf_protection")


def delete_password_logs(db: Session, file_ids: list[int] | Select[tuple[int]]) -> int:
    """Remove private events before an authorized file loses or changes ownership."""
    return (
        db.query(ProcessingLog)
        .filter(ProcessingLog.file_id.in_(file_ids), ProcessingLog.step_name.in_(PASSWORD_LOG_STEPS))
        .delete(synchronize_session=False)
    )


def visible_processing_logs(db: Session, request: Request) -> Query:
    """Keep password labels and attempt details private, even for editors of a shared PDF."""
    # The compact protection code is only for the owner's file summary.
    query = db.query(ProcessingLog).filter(
        or_(ProcessingLog.step_name.is_(None), ProcessingLog.step_name != "pdf_protection")
    )
    ordinary = or_(ProcessingLog.step_name.is_(None), ProcessingLog.step_name.notin_(PASSWORD_LOG_STEPS))
    if not settings.multi_user_enabled:
        # A detached record has no remaining document owner. Preserve unrelated system logs.
        return query.filter(or_(ordinary, ProcessingLog.file_id.isnot(None)))

    documents = apply_owner_filter(db.query(FileRecord.id, FileRecord.owner_id), request).subquery()
    owner = get_current_owner_id(request)
    owned = documents.c.owner_id == owner if owner and owner != "anonymous" else false()
    return query.join(documents, ProcessingLog.file_id == documents.c.id).filter(or_(ordinary, owned))
