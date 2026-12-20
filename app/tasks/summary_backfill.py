"""Backfill of the short document description for documents processed before it existed.

Started by an admin with a time window and a quality level. Respects the per-account, per-Tribe and
per-source AI switches. Runs throttled, one small AI call per document. The quality level is never raised
automatically: a comparison run only reports, it does not store.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from app.celery_app import celery
from app.database import SessionLocal
from app.models import FileRecord
from app.utils.ai_consent import ai_enabled_file_condition
from app.utils.summary_ai import (
    generate_summary,
    has_summary,
    language_failed,
    mark_language_failed,
    store_summary,
    summary_fits_language,
    summary_language_mismatch,
)

logger = logging.getLogger(__name__)

#: Seconds between two queued documents, so a run cannot flood the AI provider.
SPACING_SECONDS = 3


def _needs_fix(record) -> bool:
    """A wrong-language description that no earlier rewrite has already failed to fix."""
    return summary_language_mismatch(record) and not language_failed(record)


def candidate_ids(db, days: int | None, limit: int, fix_language: bool = False) -> list[int]:
    """Newest first: documents with text, no description yet, AI allowed, within the last *days* days.

    With *fix_language*, documents whose description is in the wrong language (German vs English) come too.
    """
    query = (
        db.query(FileRecord)
        .filter(FileRecord.is_duplicate.is_(False))
        .filter(FileRecord.ocr_text.isnot(None), FileRecord.ocr_text != "")
        .filter(ai_enabled_file_condition(db))
    )
    if days:
        query = query.filter(FileRecord.created_at >= datetime.now(timezone.utc) - timedelta(days=days))
    ids: list[int] = []
    for record in query.order_by(FileRecord.id.desc()).yield_per(200):
        if not has_summary(record) or (fix_language and _needs_fix(record)):
            ids.append(record.id)
            if len(ids) >= limit:
                break
    return ids


@celery.task(name="app.tasks.summary_backfill.start_summary_backfill")
def start_summary_backfill(
    days: int | None = 90, limit: int = 500, level: str = "standard", fix_language: bool = False
) -> dict:
    """Queue one throttled task per document that still lacks a description."""
    with SessionLocal() as db:
        ids = candidate_ids(db, days, limit, fix_language)
    for position, file_id in enumerate(ids):
        summarize_document.apply_async(args=[file_id, level, fix_language], countdown=position * SPACING_SECONDS)
    logger.info("[summary-backfill] queued %d document(s), level=%s, days=%s", len(ids), level, days)
    return {"queued": len(ids), "level": level, "days": days}


@celery.task(name="app.tasks.summary_backfill.summarize_document", soft_time_limit=90, time_limit=120)
def summarize_document(file_id: int, level: str = "standard", fix_language: bool = False) -> dict:
    """Write the description of one document. Idempotent: a document with a fitting one is left alone."""
    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        if record is None or (has_summary(record) and not (fix_language and _needs_fix(record))):
            return {"skipped": True}
        result = generate_summary(record, level)
        if result is None:
            return {"skipped": True, "reason": "ai_off_or_no_text"}
        # The AI call can take seconds: read the stored metadata again so a concurrent correction is not lost.
        db.refresh(record)
        if has_summary(record) and not (fix_language and _needs_fix(record)):
            return {"skipped": True}
        if has_summary(record) and not summary_fits_language(record, result[0]):
            mark_language_failed(record)
            db.commit()
            return {"skipped": True, "reason": "language_not_fixed"}
        store_summary(record, *result)
        db.commit()
        return {"stored": True, "model": result[1]}
