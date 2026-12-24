"""Follow printed letters until the letter service has posted them. Sending itself never runs in a task."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services.letters import refresh_open

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.letters.refresh_letters", soft_time_limit=540, time_limit=600)
def refresh_letters() -> dict[str, int]:
    """Ask for the state of every letter on its way. Safe to repeat: it only reads at the service."""
    with SessionLocal() as db:
        result = refresh_open(db)
    if result["asked"] or result["failed"]:
        logger.info("Letters: %s updated, %s could not be asked", result["asked"], result["failed"])
    return result
