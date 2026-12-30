"""Look at the open tax suggestions again: after every ten answers, and when the properties changed."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.utils.tax_places import sort_again
from app.utils.tax_review import run

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.tax_review.review_tax_suggestions", soft_time_limit=540, time_limit=600)
def review_tax_suggestions(review_id: int) -> str:
    """Do one stored run. Safe to run twice: a finished run is not done again."""
    with SessionLocal() as db:
        return run(db, review_id)


@celery.task(name="app.tasks.tax_review.sort_tax_suggestions", soft_time_limit=540, time_limit=600)
def sort_tax_suggestions(owner_id: str) -> int:
    """Compare the open suggestions of *owner_id* with their properties and the people whose returns they do."""
    with SessionLocal() as db:
        changed = sort_again(db, owner_id)
    logger.info("Sorted tax suggestions again, changed %s", len(changed))
    return len(changed)


def queue_tax_sorting(owner_id: str) -> bool:
    """Queue :func:`sort_tax_suggestions`; never raises, because the settings are stored already."""
    try:
        sort_tax_suggestions.delay(owner_id)
        return True
    except Exception as exc:  # noqa: BLE001 - the next change sorts them
        logger.warning("Could not queue the sorting of tax suggestions (%s)", type(exc).__name__)
        return False
