"""Celery task for pre-computing document text embeddings.

Runs after document processing to ensure embeddings are available for
the similarity feature without requiring a user to trigger them on first
access.
"""

import logging
from datetime import datetime, timezone

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord, IntegrationDirection, IntegrationType, UserIntegration
from app.tasks.retry_config import ProviderTaskWithRetry
from app.utils import log_task_progress
from app.utils.ai_provider import is_ai_provider_configured
from app.utils.provider_limits import ProviderQuotaExceeded
from app.utils.step_manager import update_step_status

logger = logging.getLogger(__name__)

# Everything ``str.strip()`` removes. TRIM alone only removes spaces.
_WHITESPACE = "".join(char for char in map(chr, range(0x3001)) if char.isspace())


def _queue_vector_index(file_id: int) -> None:
    if not settings.vector_index_enabled:
        return
    # When a user configured Qdrant as a destination, that destination owns
    # indexing and its visible processing status. Keep the legacy automatic
    # index path only as a backwards-compatible fallback.
    with SessionLocal() as db:
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if record and record.owner_id:
            has_vector_destination = (
                db.query(UserIntegration.id)
                .filter(
                    UserIntegration.owner_id == record.owner_id,
                    UserIntegration.direction == IntegrationDirection.DESTINATION,
                    UserIntegration.integration_type == IntegrationType.VECTOR_DATABASE,
                    UserIntegration.is_active.is_(True),
                )
                .first()
                is not None
            )
            if has_vector_destination:
                return
    from app.tasks.vector_index import index_document_vectors

    index_document_vectors.delay(file_id)


@celery.task(base=ProviderTaskWithRetry, bind=True, name="compute_document_embedding")
def compute_document_embedding(self, file_id: int) -> dict:
    """Compute and cache the text embedding for a single document.

    Skips silently when the file has no OCR text or already has a cached
    embedding.  The result is stored in ``FileRecord.embedding`` for
    subsequent similarity queries.

    Args:
        file_id: Primary key of the :class:`~app.models.FileRecord`.

    Returns:
        A dict with ``status`` (``"success"`` / ``"skipped"`` / ``"error"``)
        and optional ``detail`` message.
    """
    task_id = self.request.id
    logger.info("[%s] Computing embedding for file %s", task_id, file_id)
    log_task_progress(
        task_id,
        "compute_embedding",
        "in_progress",
        f"Computing text embedding for file {file_id}",
        file_id=file_id,
    )

    with SessionLocal() as db:
        file_record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if not file_record:
            logger.warning("[%s] File %s not found, skipping embedding", task_id, file_id)
            return {"status": "skipped", "detail": "File not found"}

        from app.services.account_deletion import deletion_blocked

        if file_record.owner_id and deletion_blocked(db, file_record.owner_id):
            return {"status": "skipped", "detail": "Account deletion"}

        now = datetime.now(timezone.utc)
        update_step_status(db, file_id, "compute_embedding", "in_progress", started_at=now)

        from app.utils.similarity import embeddings_would_leave_network, local_embeddings_active, signature_is_current

        local = local_embeddings_active()

        # Already has a cached embedding from the current model – nothing to do
        if file_record.embedding and signature_is_current(file_record.embedding_model):
            logger.info("[%s] File %s already has a cached embedding", task_id, file_id)
            log_task_progress(
                task_id,
                "compute_embedding",
                "success",
                "Embedding already cached",
                file_id=file_id,
            )
            update_step_status(db, file_id, "compute_embedding", "success", completed_at=now)
            _queue_vector_index(file_id)
            return {"status": "skipped", "detail": "Embedding already cached"}

        if not file_record.ocr_text or not file_record.ocr_text.strip():
            logger.info("[%s] File %s has no OCR text, skipping embedding", task_id, file_id)
            log_task_progress(
                task_id,
                "compute_embedding",
                "skipped",
                "No OCR text available",
                file_id=file_id,
            )
            update_step_status(db, file_id, "compute_embedding", "skipped", completed_at=now)
            return {"status": "skipped", "detail": "No OCR text available"}

        from app.utils.ai_consent import ai_enabled_for_file

        # Local embeddings never leave the machine, so the AI switch (which is
        # about sending text to an AI provider) does not apply to them.
        if not local and not ai_enabled_for_file(file_record.id, db=db):
            message = "AI processing is turned off for this account; embedding skipped"
            log_task_progress(task_id, "compute_embedding", "skipped", message, file_id=file_id)
            update_step_status(db, file_id, "compute_embedding", "skipped", completed_at=now)
            return {"status": "skipped", "detail": message}

        if not local and not is_ai_provider_configured():
            provider = (settings.ai_provider or "openai").lower()
            message = f"AI provider '{provider}' is not configured; embedding skipped"
            logger.info("[%s] %s for file %s", task_id, message, file_id)
            log_task_progress(
                task_id,
                "compute_embedding",
                "skipped",
                message,
                file_id=file_id,
            )
            update_step_status(db, file_id, "compute_embedding", "skipped", completed_at=now)
            return {"status": "skipped", "detail": message}

        if not local and embeddings_would_leave_network():
            # A choice of the operator, not a fault: the document itself is complete.
            message = "Similar documents are off: the AI is local and no local embeddings are set up"
            log_task_progress(task_id, "compute_embedding", "skipped", message, file_id=file_id)
            update_step_status(db, file_id, "compute_embedding", "skipped", completed_at=now)
            return {"status": "skipped", "detail": message}

        try:
            from app.utils.similarity import compute_and_store_embedding

            embedding = compute_and_store_embedding(db, file_record)
            completed = datetime.now(timezone.utc)
            if embedding:
                log_task_progress(
                    task_id,
                    "compute_embedding",
                    "success",
                    f"Embedding computed ({len(embedding)} dimensions)",
                    file_id=file_id,
                )
                update_step_status(db, file_id, "compute_embedding", "success", completed_at=completed)
                _queue_vector_index(file_id)
                from app.tasks.projects import queue_similar

                queue_similar(db, file_record)
                return {
                    "status": "success",
                    "detail": f"Embedding computed ({len(embedding)} dimensions)",
                }
            else:
                log_task_progress(
                    task_id,
                    "compute_embedding",
                    "failure",
                    "Embedding computation returned None",
                    file_id=file_id,
                )
                update_step_status(
                    db,
                    file_id,
                    "compute_embedding",
                    "failure",
                    error_message="Embedding computation returned None",
                    completed_at=completed,
                )
                return {"status": "error", "detail": "Embedding computation returned None"}
        except Exception as exc:
            if isinstance(exc, ProviderQuotaExceeded):
                raise
            logger.exception("[%s] Embedding computation failed for file %s: %s", task_id, file_id, exc)
            log_task_progress(
                task_id,
                "compute_embedding",
                "failure",
                f"Exception: {exc}",
                file_id=file_id,
            )
            update_step_status(
                db,
                file_id,
                "compute_embedding",
                "failure",
                error_message=str(exc),
                completed_at=datetime.now(timezone.utc),
            )
            return {"status": "error", "detail": str(exc)}


@celery.task(bind=True, name="backfill_missing_embeddings")
def backfill_missing_embeddings(self) -> dict:
    """Periodic task that computes embeddings for documents that lack them.

    Iterates over all ``FileRecord`` rows that have OCR text but no
    cached embedding and queues a :func:`compute_document_embedding`
    task for each one.  A configurable ``batch_size`` caps the number
    of tasks queued per run to avoid overwhelming the worker or the
    embedding API.

    Returns:
        A dict with the number of tasks ``queued``.
    """
    batch_size = settings.embedding_backfill_batch_size
    task_id = self.request.id
    logger.info("[%s] Backfill: scanning for files missing embeddings (batch_size=%d)", task_id, batch_size)

    from app.utils.similarity import embeddings_would_leave_network, local_embeddings_active, signature_stale_condition

    local = local_embeddings_active()
    if not local and embeddings_would_leave_network():
        logger.info("[%s] Backfill skipped: the AI is local and no local embeddings are set up", task_id)
        return {"queued": 0, "status": "skipped", "detail": "No local embeddings are set up"}
    if not local and not is_ai_provider_configured():
        provider = (settings.ai_provider or "openai").lower()
        logger.info("[%s] Backfill skipped: AI provider '%s' is not configured", task_id, provider)
        return {"queued": 0, "status": "skipped", "detail": "AI provider is not configured"}

    from sqlalchemy import func, or_

    from app.utils.ai_consent import ai_enabled_file_condition

    with SessionLocal() as db:
        # Missing embeddings, and embeddings made by another provider or model
        # (after a switch). Each run takes one bounded batch, so a switch
        # re-embeds the archive in the background and resumes after restarts.
        needs_embedding = or_(
            FileRecord.embedding.is_(None),
            FileRecord.embedding == "",
            signature_stale_condition(FileRecord.embedding_model),
        )
        query = db.query(FileRecord.id).filter(
            needs_embedding,
            FileRecord.ocr_text.isnot(None),
            # The task skips a text of only whitespace. Queued here, such documents would come back
            # in every run and take the places of documents that need an embedding.
            func.trim(FileRecord.ocr_text, _WHITESPACE) != "",
        )
        if not local:
            query = query.filter(ai_enabled_file_condition(db))
        candidates = query.order_by(FileRecord.id).limit(batch_size).all()

    queued = 0
    for (file_id,) in candidates:
        try:
            compute_document_embedding.delay(file_id)
            queued += 1
        except Exception as exc:
            logger.warning("[%s] Could not queue embedding for file %s: %s", task_id, file_id, exc)

    logger.info("[%s] Backfill: queued %d embedding tasks", task_id, queued)
    return {"queued": queued}
