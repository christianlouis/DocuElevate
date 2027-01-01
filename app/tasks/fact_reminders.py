"""Daily reminders: dates and payments in documents (#1525), missing replies (#1938), standing orders, powers of attorney,
cancellations, and dates without a letter."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services.cancellations import send_reminders as send_cancellation_reminders
from app.services.contract_dates import refresh_all
from app.services.letter_proxy import send_proof_reminders
from app.services.own_dates import send_reminders as send_own_date_reminders
from app.utils.attention_items import close_settled, produce_due_facts
from app.utils.fact_reminders import send_due_reminders
from app.utils.payment_changes import send_payment_changes
from app.utils.reply_reminders import send_reply_reminders

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.fact_reminders.send_fact_reminders", soft_time_limit=240, time_limit=300)
def send_fact_reminders() -> dict[str, int]:
    """Send one message per owner for the facts due today. Idempotent: reminders that went out are marked."""
    with SessionLocal() as db:
        try:
            produce_due_facts(db)  # questions for dates due within a week (#1585)
        except Exception as exc:  # noqa: BLE001 - reminders must still go out
            db.rollback()
            logger.warning("Due-date questions failed: %s", type(exc).__name__)
        try:
            close_settled(db)  # nobody is asked about what settled itself
        except Exception as exc:  # noqa: BLE001 - reminders must still go out
            db.rollback()
            logger.warning("Closing settled questions failed: %s", type(exc).__name__)
        result = send_due_reminders(db)
        try:
            replies = send_reply_reminders(db)
        except Exception as exc:  # noqa: BLE001 - the next hourly run tries again
            db.rollback()
            logger.warning("Reminders about replies failed: %s", type(exc).__name__)
        else:
            logger.info("Reply reminders: %d owner(s), %d matter(s)", replies["owners"], replies["matters"])
        try:
            changes = send_payment_changes(db)
        except Exception as exc:  # noqa: BLE001 - the next hourly run tries again
            db.rollback()
            logger.warning("Reminders about changed payments failed: %s", type(exc).__name__)
        else:
            logger.info("Changed payments: %d owner(s), %d payment(s)", changes["owners"], changes["changes"])
        try:
            proofs = send_proof_reminders(db)
        except Exception as exc:  # noqa: BLE001 - the next hourly run tries again
            db.rollback()
            logger.warning("Reminders about powers of attorney failed: %s", type(exc).__name__)
        else:
            logger.info("Powers of attorney that end soon: %d", proofs)
        try:
            unconfirmed = send_cancellation_reminders(db)
        except Exception as exc:  # noqa: BLE001 - the next hourly run tries again
            db.rollback()
            logger.warning("Reminders about cancellations failed: %s", type(exc).__name__)
        else:
            logger.info("Cancellations without a confirmation: %d", unconfirmed)
        try:
            refresh_all(db)  # a contract that renewed has a new day to cancel by (#2139)
            own = send_own_date_reminders(db)
        except Exception as exc:  # noqa: BLE001 - the next hourly run tries again
            db.rollback()
            logger.warning("Reminders about own dates failed: %s", type(exc).__name__)
        else:
            logger.info("Own dates named in reminders: %d", own)
    logger.info("Fact reminders: %d owner(s), %d fact(s)", result["owners"], result["facts"])
    return result
