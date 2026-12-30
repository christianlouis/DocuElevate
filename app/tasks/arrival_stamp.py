"""Give new originals a time stamp soon after they arrived."""

import logging

from app.celery_app import celery
from app.utils import arrival_stamp

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.arrival_stamp.stamp_new_originals", soft_time_limit=240, time_limit=270)
def stamp_new_originals() -> dict[str, int]:
    """Stamp what is new and look up its issuer. Safe to run more than once."""
    result = arrival_stamp.stamp_new_originals()
    if result["stamped"] or result["archive"]:
        logger.info("Time stamps for originals: %s", result)
    if result["failed"] and arrival_stamp.overdue():
        logger.error("Originals have been waiting for a time stamp for hours")
    arrival_stamp.look_up_issuers()
    return result
