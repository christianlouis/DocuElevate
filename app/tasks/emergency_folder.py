"""Clock of the emergency folder (#1543): requests, reminders, opening and closing."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services.emergency_folder import advance
from app.utils.features import feature_enabled

logger = logging.getLogger(__name__)


@celery.task(
    name="app.tasks.emergency_folder.advance_emergency_folders", soft_time_limit=500, time_limit=540, ignore_result=True
)
def advance_emergency_folders() -> dict[str, int]:
    """Do what is due. Idempotent: every step is claimed in the database. Nothing opens while the feature is off."""
    if not feature_enabled("emergency_folder"):
        return {}
    with SessionLocal() as db:
        counts = advance(db)
    if any(counts.values()):
        logger.info("Emergency folders: %s", counts)
    return counts
