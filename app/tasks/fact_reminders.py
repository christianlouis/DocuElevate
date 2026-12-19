"""Daily reminders for dates and payments found in documents (#1525)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.utils.fact_reminders import send_due_reminders

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.fact_reminders.send_fact_reminders", soft_time_limit=240, time_limit=300)
def send_fact_reminders() -> dict[str, int]:
    """Send one message per owner for the facts due today. Idempotent: reminders that went out are marked."""
    with SessionLocal() as db:
        result = send_due_reminders(db)
    logger.info("Fact reminders: %d owner(s), %d fact(s)", result["owners"], result["facts"])
    return result
