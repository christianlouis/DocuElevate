"""Classify documents that were processed before protection levels existed (#1577).

Started by an admin with a time window, a limit and a quality level.  Rules and one small AI call per document
suggest a level and the stricter one counts.  Where AI is switched off, the rules decide alone.  A document the AI
gave no usable answer for stays unclassified and can be tried again; agents treat it like D2.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import redis
from sqlalchemy.orm import Query, Session

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord
from app.tasks.agent_sidecar import queue_sidecar_refresh
from app.utils.agent_sidecar import index_month
from app.utils.protection import apply_automatic_level, metadata_of
from app.utils.protection_ai import suggest_level

logger = logging.getLogger(__name__)

#: Documents per task. The task then queues itself again, so other work gets its turn.
BATCH_SIZE = 10
#: Failed AI calls in a row, across batches, after which the run stops: the provider is down or out of quota.
MAX_FAILURES = 10
_LOCK_KEY = "protection-backfill"
#: Longer than one batch may take; every batch extends it.
_LOCK_SECONDS = 1800


@lru_cache(maxsize=1)
def _redis() -> redis.Redis:
    return redis.from_url(settings.redis_url, socket_timeout=3)


def claim_run() -> bool:
    """Reserve the only run, so that two starts do not pay twice for the same documents. False when one is active."""
    return bool(_redis().set(_LOCK_KEY, "1", nx=True, ex=_LOCK_SECONDS))


def release_run() -> None:
    """Let the next run start. Without Redis the reservation ends by itself."""
    try:
        _redis().delete(_LOCK_KEY)
    except redis.RedisError:
        logger.warning("[protection-backfill] could not release the run")


def _keep_run() -> None:
    try:
        _redis().set(_LOCK_KEY, "1", ex=_LOCK_SECONDS)
    except redis.RedisError:
        logger.warning("[protection-backfill] could not extend the run")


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
    """Classify one document; return ``stored``, ``rules`` (stored without AI), ``skipped``, ``unclear`` or ``failed``.

    The caller refreshes the companion files.
    """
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
    return "stored" if suggestion else "rules"


def _refresh_companion_files(db: Session, file_ids: list[int]) -> None:
    """Write the companion files again, and each month's index only once for the batch."""
    months = set()
    for record in db.query(FileRecord).filter(FileRecord.id.in_(file_ids)).order_by(FileRecord.id):
        month = index_month(record)
        queue_sidecar_refresh(int(record.id), db, index=month not in months)
        months.add(month)


@celery.task(name="app.tasks.protection_backfill.run_protection_backfill", soft_time_limit=1500, time_limit=1560)
def run_protection_backfill(
    days: int | None = 90,
    limit: int = 500,
    level: str = "standard",
    before_id: int | None = None,
    failures: int = 0,
) -> dict:
    """Classify the next batch, newest first, then queue the rest. Safe to start again at any time.

    *before_id* continues below a document, *failures* counts the AI calls that failed in a row so far.
    """
    _keep_run()
    counts = {"stored": 0, "rules": 0, "skipped": 0, "unclear": 0, "failed": 0}
    with SessionLocal() as db:
        query = candidate_query(db, days)
        if before_id is not None:
            query = query.filter(FileRecord.id < before_id)
        size = min(BATCH_SIZE, limit)
        ids = [row.id for row in query.with_entities(FileRecord.id).order_by(FileRecord.id.desc()).limit(size)]
        done, changed = 0, []
        for file_id in ids:
            result = classify_document(db, file_id, level)
            counts[result] += 1
            done += 1
            if result in ("stored", "rules"):
                changed.append(file_id)
            if result == "failed":
                failures += 1
            elif result in ("stored", "unclear"):  # the AI answered
                failures = 0
            if failures >= MAX_FAILURES:
                break
        _refresh_companion_files(db, changed)
    stopped = failures >= MAX_FAILURES
    last_id = ids[done - 1] if done else before_id
    if len(ids) == size and limit > size and not stopped:
        run_protection_backfill.delay(days=days, limit=limit - size, level=level, before_id=last_id, failures=failures)
    else:
        release_run()
    logger.info(
        "[protection-backfill] level=%s days=%s last_id=%s %s%s",
        level,
        days,
        last_id,
        counts,
        " stopped" if stopped else "",
    )
    return counts | {"stopped": stopped, "last_id": last_id}
