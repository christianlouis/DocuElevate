"""Create question items for "Needs you" sources that were open before #1585."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.utils.attention_items import backfill

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.attention_backfill.backfill_attention_items", soft_time_limit=540, time_limit=600)
def backfill_attention_items() -> dict[str, int]:
    """Open one item per open source. Idempotent: running it again keeps one open item per document and kind."""
    with SessionLocal() as db:
        counts = backfill(db)
    logger.info("Attention items backfilled: %s", counts)
    return counts
