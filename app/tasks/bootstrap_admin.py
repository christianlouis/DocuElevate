"""Second look for documents that reached the bootstrap admin while its account was being replaced (#1723)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.models import LocalUser
from app.services.bootstrap_admin import move_owner, refresh_search

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.bootstrap_admin.move_late_arrivals", soft_time_limit=240, time_limit=300)
def move_late_arrivals(old_owner: str, new_owner: str) -> int:
    """Move what an upload stored under *old_owner* after the switch. Runs once, and again without harm."""
    with SessionLocal() as db:
        is_admin = db.query(LocalUser.id).filter(LocalUser.email == new_owner, LocalUser.is_admin.is_(True)).first()
        old_is_account = db.query(LocalUser.id).filter(LocalUser.email == old_owner).first()
        if is_admin is None or old_is_account is not None:
            return 0
        try:
            file_ids = move_owner(db, old_owner, new_owner)
            db.commit()
        except Exception:
            db.rollback()
            raise
    refresh_search(file_ids)
    if file_ids:
        logger.info("Moved %d late document(s) to the new admin account", len(file_ids))
    return len(file_ids)
