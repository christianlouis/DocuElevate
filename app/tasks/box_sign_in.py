"""Keep Box sign-ins alive that no document has used for a while. Box ends them after 60 days."""

import logging

from app.celery_app import celery
from app.utils.box_client import renew_idle_sign_ins

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.box_sign_in.renew_box_sign_ins", soft_time_limit=540, time_limit=600)
def renew_box_sign_ins() -> dict[str, int]:
    """Renew idle Box sign-ins. Safe to repeat: a sign-in that was just renewed is left alone."""
    result = renew_idle_sign_ins()
    if result["renewed"] or result["failed"]:
        logger.info("Box sign-ins: %s renewed, %s failed", result["renewed"], result["failed"])
    return result
