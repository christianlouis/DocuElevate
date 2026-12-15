"""Numbers for the admin overview page (``/admin``).

One admin-only endpoint collects what an operator needs at a glance: whether
the instance is healthy, where someone has to step in, how many documents went
through lately, and how the accounts are doing.  Every section is computed on
its own, so one failing source (for example Redis being down) never blanks the
whole page.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import require_admin
from app.config import settings
from app.database import get_db
from app.models import (
    AuditLog,
    BackupRecord,
    CredentialCheckState,
    DocumentReviewItem,
    DocumentSplitProposal,
    FileProcessingStep,
    FileRecord,
    UserIntegration,
    UserProfile,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["admin"])

THROUGHPUT_DAYS = 14
TOP_ACCOUNTS = 5
RECENT_AUDIT_ENTRIES = 8


def _iso(value: datetime | None) -> str | None:
    """Return *value* as an ISO string, or ``None``."""
    return value.isoformat() if value else None


def _health(db: Session) -> dict[str, Any]:
    """Workers, queue depth, free work-directory space, last backup and build."""
    import redis

    from app.api.queue import _get_celery_inspect_stats, _get_redis_queue_length, _queue_names_for_monitoring
    from app.utils.workdir_capacity import workdir_capacity

    queued: int | None = None
    try:
        client = redis.Redis.from_url(settings.effective_celery_broker_url, decode_responses=True)
        queued = sum(_get_redis_queue_length(client, name) for name in _queue_names_for_monitoring())
        client.close()
    except Exception as exc:  # noqa: BLE001 - Redis being down is a state to report, not an error to raise
        logger.warning("Admin overview could not read queue lengths: %s", type(exc).__name__)

    celery_stats = _get_celery_inspect_stats()
    last_backup = (
        db.query(BackupRecord).filter(BackupRecord.status == "ok").order_by(BackupRecord.created_at.desc()).first()
    )
    return {
        "workers_online": celery_stats.get("workers_online", 0),
        "active_tasks": len(celery_stats.get("active", [])),
        "queued_tasks": queued,
        "workdir": workdir_capacity().as_dict(),
        "last_backup_at": _iso(last_backup.created_at) if last_backup else None,
        "last_backup_verification": last_backup.verification_status if last_backup else None,
        "version": settings.version,
        "git_sha": (getattr(settings, "git_sha", "") or "")[:7],
        "build_date": getattr(settings, "build_date", None),
    }


def _attention(db: Session) -> dict[str, int]:
    """Counts of things that wait for someone to step in."""
    from app.api.queue import _get_db_processing_summary

    summary = _get_db_processing_summary(db)
    return {
        "failed_documents": int(summary.get("failed", 0)),
        "delivery_incomplete": int(summary.get("delivery_incomplete", 0)),
        "paused_destinations": db.query(func.count(UserIntegration.id))
        .filter(UserIntegration.paused_at.isnot(None))
        .scalar()
        or 0,
        "failing_credentials": db.query(func.count(CredentialCheckState.id))
        .filter(CredentialCheckState.failure_count > 0, CredentialCheckState.recovered.is_(False))
        .scalar()
        or 0,
        "splits_to_review": db.query(func.count(DocumentSplitProposal.id))
        .filter(DocumentSplitProposal.status == "needs_review")
        .scalar()
        or 0,
        "documents_to_review": db.query(func.count(DocumentReviewItem.id))
        .filter(DocumentReviewItem.status == "pending")
        .scalar()
        or 0,
    }


def _throughput(db: Session, now: datetime) -> list[dict[str, Any]]:
    """Documents received and documents with a failed step, per day, oldest first."""
    first_day = (now - timedelta(days=THROUGHPUT_DAYS - 1)).date()
    since = datetime.combine(first_day, datetime.min.time(), tzinfo=timezone.utc)

    received_day = func.date(FileRecord.created_at)
    received = dict(
        db.query(received_day, func.count(FileRecord.id))
        .filter(FileRecord.created_at >= since)
        .group_by(received_day)
        .all()
    )
    failed_day = func.date(FileProcessingStep.updated_at)
    failed = dict(
        db.query(failed_day, func.count(func.distinct(FileProcessingStep.file_id)))
        .filter(FileProcessingStep.status == "failure", FileProcessingStep.updated_at >= since)
        .group_by(failed_day)
        .all()
    )
    days = []
    for offset in range(THROUGHPUT_DAYS):
        day = first_day + timedelta(days=offset)
        key = day.isoformat()
        # func.date() yields a string on SQLite and a date on PostgreSQL.
        days.append(
            {
                "date": key,
                "received": int(received.get(key) or received.get(day) or 0),
                "failed": int(failed.get(key) or failed.get(day) or 0),
            }
        )
    return days


def _accounts(db: Session, now: datetime) -> dict[str, Any]:
    """Account totals and the most active accounts of the last 30 days."""
    month_ago = now - timedelta(days=30)
    top = (
        db.query(FileRecord.owner_id, func.count(FileRecord.id).label("documents"))
        .filter(FileRecord.owner_id.isnot(None), FileRecord.created_at >= month_ago)
        .group_by(FileRecord.owner_id)
        .order_by(func.count(FileRecord.id).desc())
        .limit(TOP_ACCOUNTS)
        .all()
    )
    return {
        "total": db.query(func.count(UserProfile.id)).scalar() or 0,
        "new_last_7_days": db.query(func.count(UserProfile.id))
        .filter(UserProfile.created_at >= now - timedelta(days=7))
        .scalar()
        or 0,
        "blocked": db.query(func.count(UserProfile.id)).filter(UserProfile.is_blocked.is_(True)).scalar() or 0,
        "documents_total": db.query(func.count(FileRecord.id)).scalar() or 0,
        "most_active": [{"user_id": owner, "documents_last_30_days": int(count)} for owner, count in top],
    }


def _recent_actions(db: Session) -> list[dict[str, Any]]:
    """Latest audit log entries, without their free-form details."""
    rows = db.query(AuditLog).order_by(AuditLog.timestamp.desc()).limit(RECENT_AUDIT_ENTRIES).all()
    return [
        {
            "timestamp": _iso(row.timestamp),
            "user": row.user,
            "action": row.action,
            "resource_type": row.resource_type,
            "severity": row.severity,
        }
        for row in rows
    ]


@router.get("/overview", summary="Instance overview for administrators")
def admin_overview(
    db: Annotated[Session, Depends(get_db)],
    _admin: Annotated[dict, Depends(require_admin)],
) -> dict[str, Any]:
    """Return health, items needing attention, throughput, accounts and recent admin actions.

    A section that cannot be computed is returned as ``None`` and listed under
    ``unavailable`` so the page can say so instead of showing zeros.
    """
    now = datetime.now(timezone.utc)
    sections: dict[str, Callable[[], Any]] = {
        "health": lambda: _health(db),
        "attention": lambda: _attention(db),
        "throughput": lambda: _throughput(db, now),
        "accounts": lambda: _accounts(db, now),
        "recent_actions": lambda: _recent_actions(db),
    }
    result: dict[str, Any] = {"generated_at": now.isoformat(), "unavailable": []}
    for name, build in sections.items():
        try:
            result[name] = build()
        except Exception:  # noqa: BLE001 - one failing source must not blank the page
            logger.exception("Admin overview section %s failed", name)
            db.rollback()
            result[name] = None
            result["unavailable"].append(name)
    return result
