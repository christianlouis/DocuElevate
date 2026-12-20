"""Remove expired demo accounts and wipe the demo every night (#1534)."""

import logging

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.utils.demo import expire_demo_accounts

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.demo_cleanup.expire_demo_accounts", soft_time_limit=240, time_limit=300)
def expire_demo_accounts_task() -> int:
    """Delete demo accounts whose 60 minutes are over, with all their data."""
    if not settings.demo_mode:
        return 0
    with SessionLocal() as db:
        return expire_demo_accounts(db)


@celery.task(name="app.tasks.demo_cleanup.wipe_demo", soft_time_limit=540, time_limit=600)
def wipe_demo_task() -> int:
    """Delete every demo account, also ones that have not expired yet."""
    if not settings.demo_mode:
        return 0
    with SessionLocal() as db:
        removed = expire_demo_accounts(db, everything=True)
    logger.info("Demo wipe removed %d account(s)", removed)
    return removed
