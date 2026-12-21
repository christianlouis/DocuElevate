"""Build disposable, size-limited delivery copies outside the upload workers."""

import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from app.celery_app import celery
from app.database import SessionLocal
from app.models import FileProcessingStep, FileRecord, IntegrationDirection, ProcessingLog, UserIntegration
from app.utils.i18n import translate
from app.utils.logging import log_task_progress
from app.utils.pdf_delivery import SmallerCopyNeeded, delivery_path, shrink_pdf, stored_delivery_source
from app.utils.step_manager import update_step_status
from app.utils.step_timeout import PREPARING_DELIVERY_COPY
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)


def queue_smaller_copy(task_id: str, file_id: int, destination: str, request: SmallerCopyNeeded, backlog: bool) -> None:
    """Commit the waiting state before the dedicated worker can pick up the request."""
    log_task_progress(task_id, destination, "in_progress", PREPARING_DELIVERY_COPY, file_id=file_id)
    with SessionLocal() as db:
        update_step_status(
            db, file_id, destination, "in_progress", PREPARING_DELIVERY_COPY, started_at=datetime.now(timezone.utc)
        )
    try:
        prepare_delivery_copy.apply_async(
            args=(file_id, destination, "shrink"),
            kwargs={
                "target_bytes": request.target_bytes,
                "size_error": str(request),
                "backlog": backlog,
                "split_fallback": request.split_fallback,
            },
            priority=9 if backlog else 0,
        )
    except Exception:
        log_task_progress(task_id, destination, "failure", translate("delivery.queue_failed"), file_id=file_id)
        raise


def _source(file_id: int, destination: str, integration_id: int) -> tuple[Path, str, datetime | None] | None:
    with SessionLocal() as db:
        step = db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=destination).first()
        if not step or step.status != "in_progress" or step.error_message != PREPARING_DELIVERY_COPY:
            return None
        integration = (
            db.query(UserIntegration)
            .filter_by(id=integration_id, is_active=True, direction=IntegrationDirection.DESTINATION)
            .first()
        )
        if not integration:
            raise ValueError
        record = db.query(FileRecord).filter_by(id=file_id, owner_id=integration.owner_id).first()
        if not record or not has_file_role(record, integration.owner_id, db, minimum_role="owner"):
            raise ValueError
        source = stored_delivery_source(record.processed_file_path)
        if source is None:
            raise ValueError
        return source, integration.owner_id, step.started_at


@celery.task(bind=True, soft_time_limit=270, time_limit=300, max_retries=0, acks_late=True)
def prepare_delivery_copy(
    self,
    file_id: int,
    destination: str,
    mode: str,
    *,
    target_bytes: int,
    size_error: str,
    backlog: bool = False,
    split_fallback: bool = False,
) -> dict[str, str]:
    """Prepare a copy for a waiting upload and resume only that destination.

    With ``split_fallback`` the destination splits PDFs that are still too large.
    The smallest copy Ghostscript produced is then used even above the target,
    and the original is used unchanged when no smaller copy could be made, so
    the upload continues with "split" instead of failing.
    """
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    output = delivery_path(file_id, destination)
    integration_id = int(destination.removeprefix("upload_to_user_integration_"))
    if mode != "shrink":
        raise ValueError("Invalid copy mode")
    error = translate("delivery.queue_failed")
    started_at = None
    marker: str | None = PREPARING_DELIVERY_COPY
    try:
        source = _source(file_id, destination, integration_id)
        if not source:
            return {"status": "Skipped"}
        path, owner_id, started_at = source
        original = path.stat()
        if (
            not output.is_file()
            or output.stat().st_mtime_ns < original.st_mtime_ns
            or (output.stat().st_size > target_bytes and not split_fallback)
        ):
            data = shrink_pdf(str(path), target_bytes, best_effort=split_fallback)
            if not data and split_fallback:
                logger.info("No smaller copy for file %d; the destination splits the original", file_id)
                data = path.read_bytes()
            if not data:
                error = size_error
                raise ValueError
            output.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
                candidate = Path(tmp) / "copy.pdf"
                candidate.write_bytes(data)
                if (
                    _source(file_id, destination, integration_id) != source
                    or path.stat().st_mtime_ns != original.st_mtime_ns
                ):
                    # The source changed while Ghostscript ran. Only fail our original attempt.
                    raise ValueError
                os.replace(candidate, output)
        with SessionLocal() as db:
            # Keep the handoff visible to the stall monitor even if the worker
            # dies before publishing. Clearing the marker prevents duplicate
            # pdf_tools deliveries from publishing the upload a second time.
            handoff = datetime.now(timezone.utc)
            changed = (
                db.query(FileProcessingStep)
                .filter_by(
                    file_id=file_id,
                    step_name=destination,
                    status="in_progress",
                    error_message=marker,
                    started_at=started_at,
                )
                .update({"error_message": None, "started_at": handoff})
            )
            db.commit()
            if not changed:
                return {"status": "Skipped"}
            started_at, marker = handoff, None
        upload_to_user_integration.apply_async(
            args=(str(path), integration_id),
            kwargs={"file_id": file_id},
            priority=9 if backlog else 0,
            headers={"redelivery_owner": owner_id} if backlog else {},
        )
    except Exception:
        # A concurrent upload, timeout, or deletion owns its newer state.
        with SessionLocal() as db:
            waiting = db.query(FileProcessingStep).filter_by(
                file_id=file_id, step_name=destination, status="in_progress", error_message=marker
            )
            if started_at is not None:
                waiting = waiting.filter_by(started_at=started_at)
            if not waiting.update(
                {"status": "failure", "error_message": error, "completed_at": datetime.now(timezone.utc)}
            ):
                return {"status": "Skipped"}
            db.add(
                ProcessingLog(
                    task_id=self.request.id, file_id=file_id, step_name=destination, status="failure", message=error
                )
            )
            db.commit()
        return {"status": "Failed"}
    return {"status": "Queued"}
