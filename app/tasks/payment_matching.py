"""Find the receipts that belong to payments (#1606), by rule and without AI."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services.payment_matching import run

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.payment_matching.match_payments", soft_time_limit=240, time_limit=300)
def match_payments(owner_id: str, file_id: int | None = None) -> dict[str, int]:
    """Match a person's payments and receipts.  Idempotent: links that are there already stay."""
    with SessionLocal() as db:
        counts = run(db, owner_id, file_id)
        db.commit()
    # Counts only: amounts and names never go into the log.
    logger.info("Payments matched: %s linked, %s suggested", counts["linked"], counts["suggested"])
    return counts
