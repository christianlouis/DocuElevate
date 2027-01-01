"""Look once a day for regular mail that did not arrive (#1947)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services.missing_documents import count_everyone
from app.services.regular_mail import check_everyone
from app.utils.features import feature_enabled

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.regular_mail.find_missing_mail", soft_time_limit=1500, time_limit=1800)
def find_missing_mail() -> dict[str, int]:
    """Safe to repeat: a second run on the same day finds nothing new. Reads stored details only, no AI."""
    if not feature_enabled("tax_and_deadlines"):
        return {"owners": 0, "new": 0, "failed": 0}
    with SessionLocal() as db:
        counts = check_everyone(db)
        count_everyone(db)  # for the card on the start page (#1948)
    logger.info("Missing regular mail: %s", counts)
    return counts
