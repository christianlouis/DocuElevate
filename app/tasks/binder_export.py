"""Render and clean up print-ready year binders (#1619)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.utils.binder import delete_expired, run_export

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.binder_export.build_binder", soft_time_limit=540, time_limit=600)
def build_binder(export_id: int) -> str:
    """Render one binder PDF.  Safe to run twice: only a pending binder is rendered."""
    with SessionLocal() as db:
        return run_export(db, export_id)


@celery.task(name="app.tasks.binder_export.delete_expired_binders", soft_time_limit=120, time_limit=180)
def delete_expired_binders() -> int:
    """Delete binder PDFs 24 hours after they were requested."""
    with SessionLocal() as db:
        removed = delete_expired(db)
    if removed:
        logger.info("Deleted %d expired binder(s)", removed)
    return removed
