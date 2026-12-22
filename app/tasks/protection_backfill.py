"""Classify documents that were processed before protection levels existed (#1577).

Started by an admin with a time window, a limit and a quality level.  Rules and one small AI call per document
suggest a level and the stricter one counts.  Where AI is switched off, the rules decide alone.  A document the AI
gave no usable answer for stays unclassified and can be tried again; agents treat it like D2.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Query, Session

from app.celery_app import celery
from app.database import SessionLocal
from app.models import FileRecord
from app.tasks.agent_sidecar import queue_sidecar_refresh
from app.utils.protection import apply_automatic_level, metadata_of
from app.utils.protection_ai import suggest_level

logger = logging.getLogger(__name__)

#: Documents per task. The task then queues itself again, so other work gets its turn.
BATCH_SIZE = 10


def candidate_query(db: Session, days: int | None, *, classified: bool = False) -> Query:
    """Documents of the last *days* days (None: all) without a level, or with *classified* those that have one."""
    level = FileRecord.protection_level
    query = db.query(FileRecord).filter(
        level.isnot(None) if classified else level.is_(None),
        FileRecord.is_duplicate.is_(False),
        FileRecord.deleted_at.is_(None),
    )
    if days:
        query = query.filter(FileRecord.created_at >= datetime.now(timezone.utc) - timedelta(days=days))
    return query


def classify_document(db: Session, file_id: int, level: str) -> str:
    """Classify one document and return ``stored``, ``skipped``, ``unclear`` or ``failed``."""
    record = db.get(FileRecord, file_id)
    if record is None or record.protection_level is not None:
        return "skipped"
    try:
        suggestion = suggest_level(record, level)
    except Exception as exc:  # noqa: BLE001 - one document must not stop the run
        logger.warning("[protection-backfill] file %s: AI call failed (%s)", file_id, type(exc).__name__)
        db.rollback()
        return "failed"
    if suggestion is not None and suggestion[0] is None:
        db.rollback()
        return "unclear"
    # The AI call can take seconds: read the row again so that a level set meanwhile is kept.
    db.refresh(record, with_for_update=True)
    if record.protection_level is not None or not apply_automatic_level(
        record, metadata_of(record), suggestion[0] if suggestion else None
    ):
        db.rollback()
        return "skipped"
    db.commit()
    queue_sidecar_refresh(file_id, db)
    return "stored"


@celery.task(name="app.tasks.protection_backfill.run_protection_backfill", soft_time_limit=1500, time_limit=1560)
def run_protection_backfill(
    days: int | None = 90, limit: int = 500, level: str = "standard", before_id: int | None = None
) -> dict:
    """Classify the next batch, newest first, then queue the rest. Safe to start again at any time."""
    counts = {"stored": 0, "skipped": 0, "unclear": 0, "failed": 0}
    with SessionLocal() as db:
        query = candidate_query(db, days)
        if before_id is not None:
            query = query.filter(FileRecord.id < before_id)
        size = min(BATCH_SIZE, limit)
        ids = [row.id for row in query.with_entities(FileRecord.id).order_by(FileRecord.id.desc()).limit(size)]
        for file_id in ids:
            counts[classify_document(db, file_id, level)] += 1
    # A whole batch of failed calls means the provider is down or out of quota: stop instead of trying every document.
    stopped = bool(ids) and counts["failed"] == len(ids)
    if len(ids) == size and limit > size and not stopped:
        run_protection_backfill.delay(days=days, limit=limit - size, level=level, before_id=ids[-1])
    logger.info("[protection-backfill] level=%s days=%s %s%s", level, days, counts, " stopped" if stopped else "")
    return counts | {"stopped": stopped}
