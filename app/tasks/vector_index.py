"""Celery tasks for the optional chunk-level vector index."""

import logging
from typing import TYPE_CHECKING

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import DocumentIntake, DropboxImportObject, FileRecord
from app.tasks.retry_config import BaseTaskWithRetry
from app.utils.file_privacy import apply_first_matching_privacy_rule, queue_privacy_reconciliation

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def _set_source_state(db: "Session", source_task_id: str | None, state: str, error: str | None = None) -> None:
    if not source_task_id:
        return
    intake = db.query(DocumentIntake).filter(DocumentIntake.task_id == source_task_id).first()
    if intake:
        intake.state = state
        intake.error = error
    imported = db.query(DropboxImportObject).filter(DropboxImportObject.task_id == source_task_id).first()
    if imported:
        imported.state = state


@celery.task(base=BaseTaskWithRetry, bind=True, name="index_document_vectors")
def index_document_vectors(self, file_id: int, source_task_id: str | None = None) -> dict:
    if not settings.vector_index_enabled:
        if source_task_id:
            with SessionLocal() as db:
                _set_source_state(db, source_task_id, "failed", "Vector index disabled")
                db.commit()
        return {"status": "skipped", "detail": "Vector index disabled"}

    with SessionLocal() as db:
        file_record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if not file_record:
            _set_source_state(db, source_task_id, "failed", "File not found")
            db.commit()
            return {"status": "skipped", "detail": "File not found"}
        from app.services.account_deletion import deletion_blocked

        if file_record.owner_id and deletion_blocked(db, file_record.owner_id):
            return {"status": "skipped", "detail": "Account deletion"}
        if not file_record.ocr_text or not file_record.ocr_text.strip():
            _set_source_state(db, source_task_id, "needs_ocr", "No OCR text available")
            db.commit()
            return {"status": "skipped", "detail": "No OCR text available"}

        from app.utils.ai_consent import ai_enabled_for_owner

        if not ai_enabled_for_owner(file_record.owner_id, db=db):
            _set_source_state(db, source_task_id, "skipped", "AI processing is turned off for this account")
            db.commit()
            return {"status": "skipped", "detail": "AI processing is turned off for this account"}

        privacy_changed = apply_first_matching_privacy_rule(db, file_record)
        if privacy_changed:
            # Commit the canonical authorization state before any Qdrant
            # payload can become searchable.
            db.commit()

        from app.utils.vector_index import QdrantVectorIndex

        try:
            count = QdrantVectorIndex().index_document(file_record)
        except Exception as exc:
            # ``BaseTaskWithRetry`` will reschedule intermediate failures after
            # this task body raises.  Keep the durable source ledger explicitly
            # non-terminal until Celery has exhausted that retry budget so the
            # UI and corpus reconciliation do not report false failures.
            retries = int(getattr(self.request, "retries", 0))
            max_retries = int(getattr(self, "max_retries", 0))
            state = "failed" if retries >= max_retries else "index_retrying"
            _set_source_state(db, source_task_id, state, type(exc).__name__)
            db.commit()
            raise
        db.expire_all()
        if file_record.owner_id and deletion_blocked(db, file_record.owner_id):
            QdrantVectorIndex().delete_documents([file_id], owner_id=file_record.owner_id)
            return {"status": "skipped", "detail": "Account deletion"}
        _set_source_state(db, source_task_id, "indexed")
        db.commit()
        if privacy_changed:
            # Qdrant was written with the committed flag above; refresh any
            # pre-existing Meilisearch copy as a derived-store follow-up.
            queue_privacy_reconciliation([file_id])
        logger.info("Indexed %d vector chunks for file %s", count, file_id)
        return {"status": "success", "file_id": file_id, "chunks_indexed": count}


@celery.task(bind=True, name="reindex_document_vectors")
def reindex_document_vectors(self, limit: int | None = None) -> dict:
    """Queue an idempotent index refresh for every OCR-backed document."""
    if not settings.vector_index_enabled:
        return {"status": "skipped", "detail": "Vector index disabled", "queued": 0}

    with SessionLocal() as db:
        query = (
            db.query(FileRecord.id)
            .filter(FileRecord.ocr_text.isnot(None), FileRecord.ocr_text != "")
            .order_by(FileRecord.id)
        )
        if limit is not None:
            query = query.limit(limit)
        file_ids = [row[0] for row in query.all()]

    for file_id in file_ids:
        index_document_vectors.delay(file_id)
    return {"status": "success", "queued": len(file_ids)}
