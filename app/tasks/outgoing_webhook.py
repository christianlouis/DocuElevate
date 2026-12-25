"""Background work for webhook destinations (#1558).

* ``send_tribe_webhook`` calls a webhook of a Tribe for one document.
* ``send_waiting_webhooks`` runs every minute and sends ``document.distributed`` once all other destinations of a
  document are finished.
* ``purge_webhook_calls`` removes old lines of the log.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.celery_app import celery
from app.database import SessionLocal
from app.models import FileProcessingStep, FileRecord, OutgoingWebhookCall, UserIntegration
from app.services import outgoing_webhook as service
from app.tasks.retry_config import UploadTaskWithRetry
from app.utils.destination_rules import parse_config, skip_message
from app.utils.logging import log_task_progress
from app.utils.outgoing_webhook import PayloadError
from app.utils.receipt_inbox import delivery_path_of

logger = logging.getLogger(__name__)

#: Most waiting deliveries one run looks at. Those it looked at go to the back of the line.
SWEEP_SIZE = 300


@celery.task(base=UploadTaskWithRetry, bind=True, dont_autoretry_for=(PayloadError,))
def send_tribe_webhook(self, integration_id: int, file_id: int) -> dict[str, Any]:
    """Call a webhook of a Tribe for one document, if the Tribe's rules still allow it."""
    task_id = self.request.id
    attempt = int(self.request.retries or 0) + 1
    last = attempt > int(self.max_retries or 0)
    with SessionLocal() as db:
        integration = db.get(UserIntegration, integration_id)
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if integration is None or record is None:
            return {"status": "Skipped", "reason": "gone"}
        step = service.step_name_of(integration)
        name = str(integration.name)
        refusal = service.tribe_refusal(db, integration, record)
        path = delivery_path_of(record)
        cfg = parse_config(integration.config)
        credentials = service.credentials_of(integration)
    if refusal is not None:
        log_task_progress(task_id, step, "skipped", skip_message(refusal), file_id=file_id)
        return {"status": "Skipped", "reason": refusal}
    log_task_progress(task_id, step, "in_progress", f"Calling the Tribe webhook '{name}'", file_id=file_id)
    error: str | None = None
    try:
        if path is None:
            raise PayloadError("The file of this document is missing")
        result = service.deliver(
            path, cfg, credentials, file_id=file_id, integration_id=integration_id, attempt=attempt, last=last
        )
        log_task_progress(task_id, step, "success", f"Called the Tribe webhook '{name}'", file_id=file_id)
        return result
    except Exception as exc:
        error = str(exc)[:300] if isinstance(exc, (PayloadError, service.WebhookCallError)) else type(exc).__name__
        log_task_progress(task_id, step, "failure", f"Tribe webhook '{name}': {error}", file_id=file_id)
        raise
    finally:
        with SessionLocal() as db:
            db.query(UserIntegration).filter(UserIntegration.id == integration_id).update(
                {"last_used_at": datetime.now(timezone.utc), "last_error": error}
            )
            db.commit()


@celery.task(soft_time_limit=240, time_limit=300)
def send_waiting_webhooks() -> dict[str, int]:
    """Send ``document.distributed`` for documents whose other destinations are finished."""
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    sent = waiting = dropped = 0
    with SessionLocal() as db:
        steps = (
            db.query(FileProcessingStep)
            .filter(
                FileProcessingStep.status == "pending",
                FileProcessingStep.error_message == service.WAITING_MARKER,
            )
            .order_by(FileProcessingStep.updated_at, FileProcessingStep.id)
            .limit(SWEEP_SIZE)
            .all()
        )
        for step in steps:
            integration = db.get(UserIntegration, int(str(step.step_name).rsplit("_", 1)[-1]))
            record = db.query(FileRecord).filter(FileRecord.id == step.file_id).first()
            now = datetime.now(timezone.utc)
            if integration is None or record is None or not integration.is_active:
                step.status, step.error_message, step.completed_at = "skipped", None, now
                dropped += 1
            elif not service.is_ready(db, record, integration, step.started_at or now):
                step.updated_at = now
                waiting += 1
            elif (path := delivery_path_of(record)) is None:
                step.status, step.error_message, step.completed_at = "failure", "The file is missing", now
                dropped += 1
            else:
                # Queued first: when the worker stops in between, the document is sent twice and not never.
                if step.step_name.startswith("tribe_webhook_"):
                    send_tribe_webhook.delay(integration.id, record.id)
                else:
                    upload_to_user_integration.delay(path, integration.id, record.id)
                db.query(FileProcessingStep).filter(
                    FileProcessingStep.id == step.id,
                    FileProcessingStep.status == "pending",
                    FileProcessingStep.error_message == service.WAITING_MARKER,
                ).update({"error_message": None}, synchronize_session=False)
                sent += 1
            db.commit()
    return {"sent": sent, "waiting": waiting, "dropped": dropped}


@celery.task(soft_time_limit=240, time_limit=300)
def purge_webhook_calls() -> int:
    """Remove lines of the log that are older than :data:`app.services.outgoing_webhook.KEEP_CALLS`."""
    with SessionLocal() as db:
        removed = (
            db.query(OutgoingWebhookCall)
            .filter(OutgoingWebhookCall.created_at < datetime.now(timezone.utc) - service.KEEP_CALLS)
            .delete(synchronize_session=False)
        )
        db.commit()
    return int(removed)
