"""Monthly receipts reminder (#1620): runs hourly, sends from 07:00 instance time on the person's chosen day."""

import logging

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.utils.fact_reminders import REMINDER_HOUR, instance_now
from app.utils.receipt_session import send_reminders

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.receipt_reminders.send_receipt_reminders", soft_time_limit=240, time_limit=300)
def send_receipt_reminders() -> int:
    """Send the reminders due today.  Idempotent: the session month of the last reminder is stored per person."""
    local = instance_now()
    if local.hour < REMINDER_HOUR:
        return 0
    with SessionLocal() as db:
        sent = send_reminders(db, local.date(), settings.public_base_url or "")
    logger.info("Receipts reminders: %d owner(s)", sent)
    return sent
