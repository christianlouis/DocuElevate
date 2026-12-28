import logging
import threading
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from app.database import SessionLocal
from app.models import FileProcessingStep, FileRecord, ProcessingLog


class TaskLogCollector(logging.Handler):
    """
    A logging handler that buffers log messages per Celery task ID.

    When log_task_progress() is called, it drains the buffered messages
    for that task and stores them in the ProcessingLog.detail field.
    This captures all logger.info/error/warning output automatically.
    """

    def __init__(self) -> None:
        super().__init__()
        self._buffers: defaultdict[str, list[str]] = defaultdict(list)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        """Buffer a log record if it contains a task ID marker like [task-id]."""
        try:
            msg = self.format(record)
            # Extract task_id from messages formatted as "[task_id] ..."
            if msg and "[" in msg and "]" in msg:
                start = msg.index("[")
                end = msg.index("]", start)
                task_id = msg[start + 1 : end].strip()
                if task_id and len(task_id) >= 8:
                    with self._lock:
                        self._buffers[task_id].append(msg)
        except (ValueError, IndexError) as exc:
            logging.getLogger(__name__).debug("Could not parse task id from log record: %s", exc)

    def drain(self, task_id: str) -> str:
        """Return and clear all buffered messages for a task ID."""
        with self._lock:
            messages = self._buffers.pop(task_id, [])
        return "\n".join(messages) if messages else ""


# Singleton collector instance
_collector = TaskLogCollector()
_collector.setLevel(logging.DEBUG)
_collector_installed = False


def _ensure_collector_installed() -> None:
    """Install the TaskLogCollector on the root logger (once)."""
    global _collector_installed
    if not _collector_installed:
        root = logging.getLogger()
        # Avoid duplicate handlers
        if _collector not in root.handlers:
            root.addHandler(_collector)
        _collector_installed = True


# Statuses that end a step.
_FINISHED_STATUSES = ("success", "warning", "failure", "skipped")
# Those after which nobody has to look at a delivery.
_DELIVERED_STATUSES = ("success", "warning", "skipped")


def log_task_progress(
    task_id: str,
    step_name: str,
    status: str,
    message: str | None = None,
    file_id: int | None = None,
    detail: str | None = None,
) -> None:
    """
    Logs the progress of a Celery task to the database.

    If no explicit detail is provided, automatically drains any buffered
    worker log output for this task ID and stores it as the detail.

    Also updates the FileProcessingStep table for definitive status tracking.

    Args:
        task_id: The Celery task ID
        step_name: Name of the processing step
        status: Current status (pending, in_progress, success, warning, failure, skipped). "warning" means
            that the step finished, but with a degraded result
        message: Short summary message
        file_id: Optional associated file record ID
        detail: Optional verbose log output for diagnostics.
                If not provided, buffered logger output is used automatically.
    """
    # Auto-capture buffered log output when no explicit detail is given
    if not detail and task_id:
        _ensure_collector_installed()
        collected = _collector.drain(task_id)
        if collected:
            detail = collected

    try:
        with SessionLocal() as db:
            # Update FileProcessingStep table (for status tracking) if file_id is provided
            if file_id and step_name:
                # Find or create the step record
                step_query = (
                    db.query(FileProcessingStep)
                    .filter(FileProcessingStep.file_id == file_id, FileProcessingStep.step_name == step_name)
                    .with_for_update()
                )
                step_record = step_query.first()

                now = datetime.now(timezone.utc)

                if not step_record:
                    # Create new step record
                    step_record = FileProcessingStep(
                        file_id=file_id,
                        step_name=step_name,
                        status=status,
                        started_at=now if status == "in_progress" else None,
                        completed_at=now if status in _FINISHED_STATUSES else None,
                        error_message=message if status == "failure" else None,
                    )
                    db.add(step_record)
                else:
                    # Update existing step record
                    latest_log = None
                    if status == "in_progress" and (
                        (step_record.status == "in_progress" and step_record.started_at)
                        or (step_record.status == "failure" and step_record.completed_at)
                    ):
                        latest_log = (
                            db.query(ProcessingLog)
                            .filter(ProcessingLog.file_id == file_id, ProcessingLog.step_name == step_name)
                            .order_by(ProcessingLog.id.desc())
                            .first()
                        )
                    same_timed_out_attempt = (
                        status == "in_progress"
                        and step_record.status == "failure"
                        and (step_record.error_message or "").startswith("Step timeout after ")
                        and latest_log is not None
                        and latest_log.task_id == task_id
                        and latest_log.status == "in_progress"
                    )
                    # Celery self.retry keeps the task ID. After the monitor closes
                    # that attempt, preserve the terminal timeout instead of reopening it.
                    new_attempt = (
                        status == "in_progress"
                        and not same_timed_out_attempt
                        and (
                            step_record.status != "in_progress"
                            or not step_record.started_at
                            or latest_log is None
                            or latest_log.task_id != task_id
                        )
                    )
                    if not same_timed_out_attempt:
                        step_record.status = status
                    if new_attempt:
                        step_record.started_at = now
                    if not same_timed_out_attempt and status in _FINISHED_STATUSES:
                        step_record.completed_at = now
                    if not same_timed_out_attempt and status == "failure":
                        step_record.error_message = message or detail
                    elif not same_timed_out_attempt and status == "in_progress" and new_attempt:
                        # A retry must not retain terminal fields from the prior attempt.
                        step_record.completed_at = None
                        step_record.error_message = None

            # Log to ProcessingLog (for historical viewing)
            log_entry = ProcessingLog(
                task_id=task_id,
                step_name=step_name,
                status=status,
                message=message,
                file_id=file_id,
                detail=detail,
            )
            db.add(log_entry)

            db.commit()
            if status == "failure" and file_id and step_name.startswith("upload_to_"):
                _open_delivery_question(db, file_id, step_name)
                _push_delivery_failed(db, file_id)
            elif status in _DELIVERED_STATUSES and file_id and step_name.startswith("upload_to_"):
                _settle_delivery_question(db, file_id)
    except Exception:
        # Database errors in logging should never crash the calling task
        logging.getLogger(__name__).debug(
            f"Failed to log task progress to database: {step_name} - {status}", exc_info=True
        )


def _open_delivery_question(db: Any, file_id: int, step_name: str) -> None:
    """Ask the owner whether to retry a failed delivery (#1585). Never raises."""
    try:
        from app.utils.attention_items import produce_delivery

        produce_delivery(db, file_id, step_name)
        db.commit()
    except Exception:
        db.rollback()
        logging.getLogger(__name__).debug("Delivery question skipped", exc_info=True)


def _settle_delivery_question(db: Any, file_id: int) -> None:
    """Take the question about a failed delivery back when the document got there after all. Never raises."""
    try:
        from app.utils.attention_items import settle_delivery

        if settle_delivery(db, file_id):
            db.commit()
    except Exception:
        db.rollback()
        logging.getLogger(__name__).debug("Delivery question not settled", exc_info=True)


def _push_delivery_failed(db: Any, file_id: int) -> None:
    """Tell the owner once per window that a delivery ended in a failure. Never raises."""
    try:
        from app.utils.attention_push import notify_attention
        from app.utils.user_notification import EVENT_DELIVERY_FAILED

        owner_id = db.query(FileRecord.owner_id).filter(FileRecord.id == file_id).scalar()
        notify_attention(owner_id, EVENT_DELIVERY_FAILED, file_id)
    except Exception:
        logging.getLogger(__name__).debug("Delivery failure push skipped", exc_info=True)
