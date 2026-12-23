"""Daily round over open questions: mail with answer links and one push per person (#1587, #1635)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.utils.attention_digest import run_rounds

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.attention_digest.send_attention_digests", soft_time_limit=600, time_limit=660)
def send_attention_digests() -> dict[str, int]:
    """Run the round of everyone whose hour it is. Idempotent: each person's round is claimed once a day."""
    with SessionLocal() as db:
        result = run_rounds(db)
    logger.info("Daily round: %d mail(s), %d push(es)", result["mails"], result["pushes"])
    return result
