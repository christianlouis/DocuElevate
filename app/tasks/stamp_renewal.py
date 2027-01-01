"""Once a day: when do the time stamps run out, and which ones have to be renewed (#2108)."""

import logging

from app import database
from app.celery_app import celery
from app.config import settings
from app.utils import stamp_renewal

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.stamp_renewal.renew_stamps", soft_time_limit=1500, time_limit=1560)
def renew_stamps() -> dict[str, int]:
    """Note when new stamps run out and, with the switch on, renew what is due. Safe to run more than once."""
    result = {"read": stamp_renewal.note_expiry(), "renewed": 0}
    if settings.arrival_stamp_renewal_enabled:
        try:
            for _ in range(stamp_renewal.MAX_TREES):
                covered = stamp_renewal.renew()
                if not covered:
                    break
                result["renewed"] += covered
        except stamp_renewal.NotRenewed as exc:
            logger.warning("Time stamps were not renewed: %s", exc)
    with database.SessionLocal() as db:
        status = stamp_renewal.status(db)
    if status["due"]:
        level = logging.ERROR if status["urgent"] else logging.WARNING
        logger.log(
            level,
            "%d time stamp(s) have to be renewed, the first runs out on %s",
            status["due"],
            status["first_expiry"].date(),
        )
    if any(result.values()):
        logger.info("Renewal of time stamps: %s", result)
    return result
