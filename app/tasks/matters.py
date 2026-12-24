"""Look after matters once a day (#1936): ask what had to wait, and close what has been quiet for 90 days."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services.matters import ask_waiting, close_quiet, drop_empty

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.matters.tend_matters", soft_time_limit=540, time_limit=600)
def tend_matters() -> dict[str, int]:
    """Safe to repeat: a second run on the same day finds nothing left to do."""
    with SessionLocal() as db:
        counts = {"looked_at": ask_waiting(db), "closed": close_quiet(db), "dropped": drop_empty(db)}
        db.commit()
    logger.info("Matters: %s", counts)
    return counts
