"""Celery tasks for the optional chunk-level vector index."""

import logging
import time
from typing import TYPE_CHECKING

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import DocumentIntake, DropboxImportObject, FileRecord
from app.tasks.retry_config import BaseTaskWithRetry
from app.utils.file_privacy import apply_first_matching_privacy_rule, queue_privacy_reconciliation

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.utils.vector_index import IndexSource

logger = logging.getLogger(__name__)

# A rebuild hands out this many documents, then waits before the next ones,
# so that it does not bury new documents in the worker queue.
REINDEX_PAGE_SIZE = 200
REINDEX_PAGE_DELAY_SECONDS = 30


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


def index_source(source: "IndexSource", *, started_at: float) -> tuple[int, str | None]:
    """Index a document without holding a database session.

    Returns the number of chunks and, when the document was deleted, moved to
    somebody else or emptied in the meantime, the reason why its chunks were
    removed again.
    """
    from app.services.account_deletion import deletion_blocked
    from app.utils.vector_index import QdrantVectorIndex

    index = QdrantVectorIndex()
    count = index.index_document(source, started_at=started_at)

    with SessionLocal() as db:
        current = (
            db.query(
                FileRecord.owner_id,
                FileRecord.tenant_id,
                FileRecord.tribe_id,
                FileRecord.is_private,
                FileRecord.ocr_text,
            )
            .filter(FileRecord.id == source.id)
            .first()
        )
        blocked = bool(source.owner_id and deletion_blocked(db, source.owner_id))
    if blocked:
        gone = "Account deletion"
    elif current is None:
        gone = "File not found"
    elif current.owner_id != source.owner_id:
        gone = "Owner changed"
    elif not (current.ocr_text or "").strip():
        gone = "No OCR text available"
    else:
        access = (current.tenant_id, current.tribe_id, bool(current.is_private))
        if access != (source.tenant_id, source.tribe_id, source.is_private):
            index.set_document_access(
                source.id, owner_id=source.owner_id, tenant_id=access[0], tribe_id=access[1], is_private=access[2]
            )
        return count, None
    index.delete_documents([source.id], owner_id=source.owner_id)
    return 0, gone


@celery.task(base=BaseTaskWithRetry, bind=True, name="index_document_vectors")
def index_document_vectors(self, file_id: int, source_task_id: str | None = None) -> dict:
    """Replace the searchable chunks of one document."""
    if not settings.vector_index_enabled:
        if source_task_id:
            with SessionLocal() as db:
                _set_source_state(db, source_task_id, "failed", "Vector index disabled")
                db.commit()
        return {"status": "skipped", "detail": "Vector index disabled"}

    from app.utils.vector_index import IndexSource, QdrantVectorIndex

    # Taken before the document is read: the job that started last has the newest text.
    started_at = time.time()
    with SessionLocal() as db:
        file_record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if not file_record:
            _set_source_state(db, source_task_id, "failed", "File not found")
            db.commit()
            return {"status": "skipped", "detail": "File not found"}
        from app.services.account_deletion import deletion_blocked

        if file_record.owner_id and deletion_blocked(db, file_record.owner_id):
            return {"status": "skipped", "detail": "Account deletion"}
        has_text = bool((file_record.ocr_text or "").strip())
        privacy_changed = False
        if not has_text:
            _set_source_state(db, source_task_id, "needs_ocr", "No OCR text available")
            db.commit()
        else:
            from app.utils.ai_consent import ai_enabled_for_file

            if not ai_enabled_for_file(file_record.id, db=db):
                _set_source_state(db, source_task_id, "skipped", "AI processing is turned off for this account")
                db.commit()
                return {"status": "skipped", "detail": "AI processing is turned off for this account"}

            privacy_changed = apply_first_matching_privacy_rule(db, file_record)
            if privacy_changed:
                # Commit the canonical authorization state before any Qdrant
                # payload can become searchable.
                db.commit()
        source = IndexSource.from_record(file_record)

    # No session is open from here on: embedding a long document takes minutes,
    # and the connection pool is small.
    if not has_text:
        # Chunks of an earlier text must not be found any more.
        QdrantVectorIndex().delete_documents([file_id], owner_id=source.owner_id)
        return {"status": "skipped", "detail": "No OCR text available"}

    try:
        count, gone = index_source(source, started_at=started_at)
    except Exception as exc:
        # ``BaseTaskWithRetry`` will reschedule intermediate failures after
        # this task body raises.  Keep the durable source ledger explicitly
        # non-terminal until Celery has exhausted that retry budget so the
        # UI and corpus reconciliation do not report false failures.
        retries = int(getattr(self.request, "retries", 0))
        max_retries = int(getattr(self, "max_retries", 0))
        state = "failed" if retries >= max_retries else "index_retrying"
        with SessionLocal() as db:
            _set_source_state(db, source_task_id, state, type(exc).__name__)
            db.commit()
        raise
    if gone:
        if gone != "Account deletion":
            with SessionLocal() as db:
                _set_source_state(db, source_task_id, "skipped", gone)
                db.commit()
        return {"status": "skipped", "detail": gone}
    with SessionLocal() as db:
        _set_source_state(db, source_task_id, "indexed")
        db.commit()
    if privacy_changed:
        # Qdrant was written with the committed flag above; refresh any
        # pre-existing Meilisearch copy as a derived-store follow-up.
        queue_privacy_reconciliation([file_id])
    logger.info("Indexed %d vector chunks for file %s", count, file_id)
    return {"status": "success", "file_id": file_id, "chunks_indexed": count}


@celery.task(name="queue_vector_reindex", soft_time_limit=240, time_limit=300)
def queue_vector_reindex(file_ids: list[int]) -> dict:
    """Queue an index refresh for the given documents, one page at a time."""
    if not settings.vector_index_enabled:
        return {"status": "skipped", "detail": "Vector index disabled", "queued": 0}
    page, rest = file_ids[:REINDEX_PAGE_SIZE], file_ids[REINDEX_PAGE_SIZE:]
    for file_id in page:
        # Lowest priority, like the corpus backfills: new documents go first.
        index_document_vectors.apply_async(args=[file_id], priority=9)
    if rest:
        queue_vector_reindex.apply_async(args=[rest], countdown=REINDEX_PAGE_DELAY_SECONDS)
    return {"status": "success", "queued": len(page), "remaining": len(rest)}


@celery.task(name="reindex_document_vectors")
def reindex_document_vectors(limit: int | None = None) -> dict:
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

    if file_ids:
        queue_vector_reindex.delay(file_ids)
    return {"status": "success", "queued": len(file_ids)}
