"""Remove documents whose time in the trash is over (#1706)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.utils.trash import purge_expired
from app.utils.trashed_copies import queue_stuck

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.trash_purge.purge_trash", soft_time_limit=540, time_limit=600)
def purge_trash() -> int:
    """Delete trashed documents older than ``TRASH_RETENTION_DAYS``.  Safe to run more than once.

    Copies at the storages that no worker took care of are queued again.
    """
    with SessionLocal() as db:
        queue_stuck(db)
        removed = purge_expired(db)
    if removed:
        logger.info("Trash purge removed %d document(s)", removed)
    return removed
