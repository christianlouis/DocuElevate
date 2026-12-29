"""End links at storage services on their last day."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services.storage_links import end_due

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.storage_links.end_storage_links", soft_time_limit=540, time_limit=600)
def end_storage_links() -> dict[str, int]:
    """End what is due. Safe to repeat: a link that is gone already counts as ended."""
    with SessionLocal() as db:
        result = end_due(db)
    if result["ended"] or result["left"]:
        logger.info("Links at storages: %s ended, %s still open", result["ended"], result["left"])
    return result
