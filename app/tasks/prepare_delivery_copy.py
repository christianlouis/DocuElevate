"""Build disposable, size-limited delivery copies outside the upload workers."""

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from app.celery_app import celery
from app.database import SessionLocal
from app.models import FileProcessingStep, FileRecord, IntegrationDirection, UserIntegration
from app.utils.i18n import translate
from app.utils.logging import log_task_progress
from app.utils.pdf_delivery import SmallerCopyNeeded, delivery_path, shrink_pdf
from app.utils.step_manager import update_step_status
from app.utils.step_timeout import PREPARING_DELIVERY_COPY
from app.utils.user_scope import has_file_role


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
            kwargs={"target_bytes": request.target_bytes, "size_error": str(request), "backlog": backlog},
            priority=9 if backlog else 0,
        )
    except Exception:
        log_task_progress(task_id, destination, "failure", translate("delivery.queue_failed"), file_id=file_id)
        raise


def _source(file_id: int, destination: str, integration_id: int) -> tuple[Path, str] | None:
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
        if not record.processed_file_path:
            raise ValueError
        return Path(record.processed_file_path), integration.owner_id


@celery.task(bind=True, soft_time_limit=270, time_limit=300, max_retries=0, acks_late=True)
def prepare_delivery_copy(
    self, file_id: int, destination: str, mode: str, *, target_bytes: int, size_error: str, backlog: bool = False
) -> dict[str, str]:
    """Prepare a copy for a waiting upload and resume only that destination."""
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    output = delivery_path(file_id, destination)
    integration_id = int(destination.removeprefix("upload_to_user_integration_"))
    if mode != "shrink":
        raise ValueError("Invalid copy mode")
    error = translate("delivery.queue_failed")
    try:
        source = _source(file_id, destination, integration_id)
        if not source:
            return {"status": "Skipped"}
        path, owner_id = source
        original = path.stat()
        if (
            not output.is_file()
            or output.stat().st_mtime_ns < original.st_mtime_ns
            or output.stat().st_size > target_bytes
        ):
            data = shrink_pdf(str(path), target_bytes)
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
                    return {"status": "Skipped"}
                os.replace(candidate, output)
        with SessionLocal() as db:
            changed = (
                db.query(FileProcessingStep)
                .filter_by(
                    file_id=file_id, step_name=destination, status="in_progress", error_message=PREPARING_DELIVERY_COPY
                )
                .update({"status": "pending", "error_message": None})
            )
            db.commit()
            if not changed:
                return {"status": "Skipped"}
        upload_to_user_integration.apply_async(
            args=(str(path), integration_id),
            kwargs={"file_id": file_id},
            priority=9 if backlog else 0,
            headers={"redelivery_owner": owner_id} if backlog else {},
        )
    except Exception:
        log_task_progress(self.request.id, destination, "failure", error, file_id=file_id)
        return {"status": "Failed"}
    return {"status": "Queued"}
