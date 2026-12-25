"""Look after matters (#1936): ask what had to wait, close what has been quiet, and let the AI look at questions."""

import logging

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.services.matters import ask_waiting, close_quiet, drop_empty
from app.utils.matter_ai import add_opinions

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.matters.tend_matters", soft_time_limit=540, time_limit=600)
def tend_matters() -> dict[str, int]:
    """Safe to repeat: a second run on the same day finds nothing left to do."""
    with SessionLocal() as db:
        counts = {"looked_at": ask_waiting(db), "closed": close_quiet(db), "dropped": drop_empty(db)}
        db.commit()
    logger.info("Matters: %s", counts)
    return counts


@celery.task(name="app.tasks.matters.judge_matter_questions", soft_time_limit=540, time_limit=600)
def judge_matter_questions() -> int:
    """Add what the AI thinks to open questions about two letters. Safe to repeat: each question is judged once."""
    if not settings.matters_ai_enabled:
        return 0
    with SessionLocal() as db:
        added = add_opinions(db)
    if added:
        logger.info("Matters: %s questions got an opinion", added)
    return added
