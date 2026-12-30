"""Copy existing documents to storage destinations whose owner asked for it, a few at a time."""

import logging
import time

from app import database
from app.celery_app import celery
from app.services import storage_copies

logger = logging.getLogger(__name__)

#: Stop queueing after this many seconds; the next run goes on a minute later.
RUN_SECONDS = 40


@celery.task(name="app.tasks.storage_copies.queue_storage_copies", soft_time_limit=100, time_limit=120)
def queue_storage_copies() -> dict[str, int]:
    """Queue the next uploads of every running copy. Safe to run more than once."""
    deadline = time.monotonic() + RUN_SECONDS
    queued = 0
    with database.SessionLocal() as db:
        for copy_id in storage_copies.running(db):
            if time.monotonic() >= deadline:
                break
            try:
                queued += storage_copies.advance(db, copy_id, deadline)
            except Exception:  # one destination must not hold up the others
                db.rollback()
                logger.exception("Storage copy %s could not go on", copy_id)
    if queued:
        logger.info("Queued %d existing document(s) for new storage destinations", queued)
    return {"queued": queued}
