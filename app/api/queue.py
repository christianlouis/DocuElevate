"""
Queue monitoring API endpoints.

Provides endpoints to query Celery/Redis queue statistics and
database-level processing status for document pipeline visibility.
"""

import logging
from typing import Any

import redis
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import require_admin
from app.config import settings
from app.database import get_db
from app.models import FileProcessingStep, FileRecord
from app.utils.delivery_status import PROCESSING_STATUS_STEPS
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/queue", tags=["queue"])

# Constants
CELERY_INSPECT_TIMEOUT = 2.0
MAX_ARGS_DISPLAY_LENGTH = 200


def _require_admin_when_auth_enabled(request: Request) -> None:
    """Allow only administrators to read queue internals.

    The statistics include task names, task arguments and the file names of
    documents in processing, across all accounts.  Auth-free single-user
    installs have no accounts to protect and keep working.
    """
    if settings.auth_enabled:
        require_admin(request)


def _require_user_when_auth_enabled(request: Request) -> None:
    """Reject anonymous callers (session or Bearer token) when authentication is on."""
    if settings.auth_enabled and get_current_owner_id(request) is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")


def _queue_names_for_monitoring() -> list[str]:
    """Return visible Celery queues, including every priority lane."""
    base_names = ["document_processor", "default", "celery", settings.celery_upload_queue, "pdf_tools"]
    names: list[str] = []
    for queue_name in dict.fromkeys(base_names):
        names.append(queue_name)
        names.extend(f"{queue_name}\x06\x16{priority}" for priority in range(1, 10))
    return names


def _get_redis_queue_length(redis_client: redis.Redis, queue_name: str) -> int | None:
    """Get the number of messages in a Redis-backed Celery queue.

    Args:
        redis_client: Connected Redis client instance.
        queue_name: Name of the Celery queue to inspect.

    Returns:
        Number of messages (tasks) waiting in the queue, or ``None`` when the
        queue could not be read. ``None`` must never be shown as ``0``: an
        unreachable broker is not an empty queue.
    """
    try:
        return int(redis_client.llen(queue_name))
    except Exception as exc:  # noqa: BLE001 - reported to the caller as "unknown"
        logger.debug("Could not read queue length for %r: %s", queue_name, type(exc).__name__)
        return None


def read_queue_depths() -> dict[str, Any]:
    """Read the length of every monitored Celery queue from Redis.

    Returns:
        A dictionary with:

        - ``queues``: queue name to length, ``None`` for a queue that could not be read
        - ``total``: sum of the readable queues, ``None`` when no queue could be read
        - ``state``: ``"ok"`` (all read), ``"partial"`` (some unreadable) or
          ``"unreachable"`` (none read, or no connection)
        - ``unreadable``: names of the queues that could not be read
    """
    names = _queue_names_for_monitoring()
    lengths: dict[str, int | None] = {name: None for name in names}
    try:
        redis_client = redis.Redis.from_url(
            settings.effective_celery_broker_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=5
        )
        try:
            for name in names:
                lengths[name] = _get_redis_queue_length(redis_client, name)
        finally:
            redis_client.close()
    except Exception as exc:  # noqa: BLE001 - a broker outage is a state to report
        logger.warning("Could not connect to Redis for queue lengths: %s", type(exc).__name__)

    readable = [length for length in lengths.values() if length is not None]
    unreadable = [name for name, length in lengths.items() if length is None]
    if not readable:
        state = "unreachable"
    elif unreadable:
        state = "partial"
    else:
        state = "ok"
    return {
        "queues": lengths,
        "total": sum(readable) if readable else None,
        "state": state,
        "unreadable": unreadable,
    }


def _get_celery_inspect_stats() -> dict[str, Any]:
    """Query the Celery inspect API for active, reserved, and scheduled tasks.

    Returns:
        Dictionary with active, reserved, and scheduled task summaries.
    """
    from app.celery_app import celery

    result: dict[str, Any] = {
        "active": [],
        "reserved": [],
        "scheduled": [],
        "workers_online": 0,
    }

    try:
        inspector = celery.control.inspect(timeout=CELERY_INSPECT_TIMEOUT)

        active = inspector.active() or {}
        reserved = inspector.reserved() or {}
        scheduled = inspector.scheduled() or {}

        result["workers_online"] = len(active)

        for _worker, tasks in active.items():
            for task in tasks:
                result["active"].append(
                    {
                        "id": task.get("id", ""),
                        "name": task.get("name", "unknown"),
                        "args": str(task.get("args", []))[:MAX_ARGS_DISPLAY_LENGTH],
                        "started": task.get("time_start"),
                    }
                )

        for _worker, tasks in reserved.items():
            for task in tasks:
                result["reserved"].append(
                    {
                        "id": task.get("id", ""),
                        "name": task.get("name", "unknown"),
                        "args": str(task.get("args", []))[:MAX_ARGS_DISPLAY_LENGTH],
                    }
                )

        for _worker, tasks in scheduled.items():
            for task in tasks:
                req = task.get("request", {})
                result["scheduled"].append(
                    {
                        "id": req.get("id", ""),
                        "name": req.get("name", "unknown"),
                        "eta": task.get("eta"),
                    }
                )
    except Exception as exc:
        logger.warning(f"Celery inspect failed (workers may be offline): {exc}")

    return result


def _get_db_processing_summary(db: Session) -> dict[str, Any]:
    """Query the database for a summary of file processing states.

    Args:
        db: SQLAlchemy database session.

    Returns:
        Dictionary with counts of files by processing state.
    """
    try:
        total_files = db.query(func.count(FileRecord.id)).scalar() or 0

        # Count files with at least one in_progress step
        processing_count = (
            db.query(func.count(func.distinct(FileProcessingStep.file_id)))
            .filter(FileProcessingStep.status == "in_progress")
            .scalar()
            or 0
        )

        # Processing failures ("needs a person") are counted apart from delivery
        # failures ("processed, waiting for a destination"), and neither while
        # something is still running.
        processing_steps = set(PROCESSING_STATUS_STEPS) | {"check_for_duplicates"}
        delivery_step = FileProcessingStep.step_name.startswith("upload_to_", autoescape=True) | (
            FileProcessingStep.step_name.startswith("queue_", autoescape=True)
        )
        in_progress_subq = (
            db.query(FileProcessingStep.file_id)
            .filter(FileProcessingStep.status == "in_progress")
            .distinct()
            .subquery()
        )
        processing_failed_subq = (
            db.query(FileProcessingStep.file_id)
            .filter(FileProcessingStep.status == "failure", FileProcessingStep.step_name.in_(processing_steps))
            .distinct()
            .subquery()
        )
        delivery_failed_subq = (
            db.query(FileProcessingStep.file_id)
            .filter(FileProcessingStep.status == "failure", delivery_step)
            .distinct()
            .subquery()
        )
        failed_count = (
            db.query(func.count(func.distinct(processing_failed_subq.c.file_id)))
            .filter(~processing_failed_subq.c.file_id.in_(db.query(in_progress_subq.c.file_id)))
            .scalar()
            or 0
        )
        delivery_incomplete_count = (
            db.query(func.count(func.distinct(delivery_failed_subq.c.file_id)))
            .filter(~delivery_failed_subq.c.file_id.in_(db.query(in_progress_subq.c.file_id)))
            .filter(~delivery_failed_subq.c.file_id.in_(db.query(processing_failed_subq.c.file_id)))
            .scalar()
            or 0
        )

        # Count files that have steps and all steps are success/skipped
        all_step_files = db.query(FileProcessingStep.file_id).distinct().subquery()
        # Files with any non-terminal step
        non_terminal = (
            db.query(FileProcessingStep.file_id)
            .filter(FileProcessingStep.status.in_(["in_progress", "pending", "failure"]))
            .distinct()
            .subquery()
        )
        completed_count = (
            db.query(func.count(func.distinct(all_step_files.c.file_id)))
            .filter(~all_step_files.c.file_id.in_(db.query(non_terminal.c.file_id)))
            .scalar()
            or 0
        )

        # Files with no processing steps at all
        files_with_steps = db.query(FileProcessingStep.file_id).distinct().subquery()
        pending_count = (
            db.query(func.count(FileRecord.id))
            .filter(~FileRecord.id.in_(db.query(files_with_steps.c.file_id)))
            .filter(FileRecord.is_duplicate.is_(False))
            .scalar()
            or 0
        )

        # Recent files being processed (last 20 in_progress or pending)
        recent_processing = (
            db.query(FileRecord.id, FileRecord.original_filename, FileProcessingStep.step_name)
            .join(FileProcessingStep, FileRecord.id == FileProcessingStep.file_id)
            .filter(FileProcessingStep.status == "in_progress")
            .order_by(FileProcessingStep.updated_at.desc())
            .limit(20)
            .all()
        )

        recent_list = [
            {"file_id": r[0], "filename": r[1] or f"File #{r[0]}", "current_step": r[2]} for r in recent_processing
        ]

        return {
            "total_files": total_files,
            "processing": processing_count,
            "failed": failed_count,
            "delivery_incomplete": delivery_incomplete_count,
            "completed": completed_count,
            "pending": pending_count,
            "recent_processing": recent_list,
        }
    except Exception as exc:
        logger.error(f"Error querying DB processing summary: {exc}")
        return {
            "total_files": 0,
            "processing": 0,
            "failed": 0,
            "delivery_incomplete": 0,
            "completed": 0,
            "pending": 0,
            "recent_processing": [],
        }


@router.get("/stats", dependencies=[Depends(_require_admin_when_auth_enabled)])
def get_queue_stats(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Get comprehensive queue and processing statistics.

    Returns queue lengths from Redis, Celery worker inspection data,
    and database-level processing summaries for the document pipeline.

    Returns:
        Dictionary containing redis queue info, celery worker info,
        and database processing summary.
    """
    # 1. Redis queue lengths (None = could not be read, never reported as 0)
    depths = read_queue_depths()

    # 2. Celery inspect
    celery_stats = _get_celery_inspect_stats()

    # 3. DB summary
    db_summary = _get_db_processing_summary(db)

    return {
        "queues": depths["queues"],
        "total_queued": depths["total"],
        "queue_state": depths["state"],
        "unreadable_queues": depths["unreadable"],
        "celery": celery_stats,
        "db_summary": db_summary,
    }


@router.get("/pending-count", dependencies=[Depends(_require_user_when_auth_enabled)])
def get_pending_count(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Get a lightweight count of queued + in-progress items for the files page banner.

    Returns:
        Dictionary with total_pending count (queued in Redis + processing in DB) and
        queue_state (``ok``, ``partial`` or ``unreachable``) so a broker outage is
        not mistaken for an empty queue.
    """
    depths = read_queue_depths()
    total_pending = depths["total"] or 0

    # DB in-progress count
    try:
        processing_count = (
            db.query(func.count(func.distinct(FileProcessingStep.file_id)))
            .filter(FileProcessingStep.status == "in_progress")
            .scalar()
            or 0
        )
        total_pending += processing_count
    except Exception:
        logger.debug("Could not query DB for processing count")

    return {"total_pending": total_pending, "queue_state": depths["state"]}
