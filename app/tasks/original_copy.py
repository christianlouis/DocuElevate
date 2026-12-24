"""Copy new originals to external storage once a minute (#1829)."""

import logging
import time

from app import database
from app.celery_app import celery
from app.utils import original_copy

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.original_copy.copy_new_originals", soft_time_limit=300, time_limit=330)
def copy_new_originals() -> dict[str, int]:
    """Copy what is new and remove copies of deleted documents.  Safe to run more than once."""
    deadline = time.monotonic() + original_copy.RUN_SECONDS
    result = {"removed": original_copy.remove_orphaned_copies(deadline)}
    try:
        result |= original_copy.copy_new_originals(deadline)
    except original_copy.CopyNotConfiguredError as exc:
        logger.error("New originals are not copied to external storage: %s", exc)
        return result
    with database.SessionLocal() as db:
        status = original_copy.copy_status(db)
    if status["overdue"]:
        logger.error("%d new original(s) still have no external copy, some for over an hour", status["waiting"])
    if any(result.values()):
        logger.info("External copies of originals: %s", result)
    return result
