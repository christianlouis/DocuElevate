"""Look for a person's contracts in their letters: on a click for all letters, every night for the new ones."""

import datetime as dt
import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services.contract_reviews import RUNNING_NOW, end_due, look_for_changes, run
from app.utils.features import feature_enabled

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.contract_reviews.review_contracts", soft_time_limit=840, time_limit=900)
def review_contracts(review_id: int) -> str:
    """Do a part of one stored run and queue the rest, so that other long jobs get their turn. Safe to repeat."""
    with SessionLocal() as db:
        state = run(db, review_id)
    if state == RUNNING_NOW:
        review_contracts.delay(review_id)
    return state


@celery.task(name="app.tasks.contract_reviews.check_contracts", soft_time_limit=840, time_limit=900)
def check_contracts() -> dict[str, int]:
    """End the contracts whose last day has passed, and look at the letters that are new. Safe to repeat."""
    if not feature_enabled("tax_and_deadlines"):
        return {"ended": 0, "started": 0}
    today = dt.date.today()
    with SessionLocal() as db:
        counts = {"ended": end_due(db, today), "started": look_for_changes(db, review_contracts.delay, today)}
    logger.info("Contracts: %s", counts)
    return counts
