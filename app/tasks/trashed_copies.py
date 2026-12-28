"""Delete the copies of a trashed document at the storages, or bring them back."""

import logging
from typing import Any

from app.celery_app import celery
from app.database import SessionLocal
from app.models import FileRecord, InAppNotification, UserProfile
from app.utils.i18n import translate
from app.utils.trash import with_trashed
from app.utils.trashed_copies import FAILED, OPEN, settle
from app.utils.user_notification import EVENT_DELIVERY_FAILED, create_in_app_notification

logger = logging.getLogger(__name__)

#: Seconds until the next try, long enough for a storage that is down for a while.
RETRY_AFTER = (60, 300, 1800, 7200)


def _say_failed(file_id: int) -> None:
    """Tell the owner once; the trash names the documents and the storages."""
    with SessionLocal() as db:
        owner_id = with_trashed(db.query(FileRecord.owner_id)).filter(FileRecord.id == file_id).scalar()
        if not owner_id:
            return
        locale = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).scalar()
        title = translate("trash.copies_failed_title", locale)
        told = db.query(InAppNotification.id).filter_by(owner_id=owner_id, title=title, is_read=False).first()
    if told is None:
        create_in_app_notification(
            owner_id, EVENT_DELIVERY_FAILED, title, translate("trash.copies_failed_text", locale)
        )


@celery.task(bind=True, max_retries=len(RETRY_AFTER), soft_time_limit=270, time_limit=300)
def settle_trashed_copies(self: Any, file_id: int) -> dict[str, int]:
    """Carry out what is open for the copies of *file_id*. Safe to run more than once."""
    tries = int(self.request.retries or 0)
    states = list(settle(file_id, last_try=tries >= len(RETRY_AFTER)).values())
    if OPEN in states:
        raise self.retry(countdown=RETRY_AFTER[tries])
    if FAILED in states:
        _say_failed(file_id)
    return {state: states.count(state) for state in set(states)}
