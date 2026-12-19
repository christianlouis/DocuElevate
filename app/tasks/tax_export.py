"""Build and clean up tax folder ZIP files (#1530)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.utils.tax_folder import delete_expired, run_export

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.tax_export.build_tax_export", soft_time_limit=540, time_limit=600)
def build_tax_export(export_id: int) -> str:
    """Build the ZIP of one export.  Safe to run twice: only a pending export is built."""
    with SessionLocal() as db:
        return run_export(db, export_id)


@celery.task(name="app.tasks.tax_export.delete_expired_tax_exports", soft_time_limit=120, time_limit=180)
def delete_expired_tax_exports() -> int:
    """Delete ZIP files and download links 24 hours after they were created."""
    with SessionLocal() as db:
        removed = delete_expired(db)
    if removed:
        logger.info("Deleted %d expired tax export(s)", removed)
    return removed
