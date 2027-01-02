"""File documents that waited for an answer about a duplicate, and keep the archive findable (app.services.duplicate_check)."""

import logging

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord
from app.services.duplicate_check import (
    forget_payload,
    hold_tribe_post,
    index_archive,
    index_looks,
    release_lonely,
    take_payload,
    undelivered,
)
from app.tasks.extract_metadata_with_gpt import file_letter

logger = logging.getLogger(__name__)

_INDEX_SECONDS = 360
_LOOK_SECONDS = 180

#: How a letter goes on that was filed before it waited: with its delivery, or with copies for the people named.
FINALIZE = "finalize"
DELIVER_TO = "deliver_to"


@celery.task(name="app.tasks.duplicate_check.file_held_document", soft_time_limit=300, time_limit=360)
def file_held_document(file_id: int) -> bool:
    """Go on with a document where the duplicate check stopped it. Safe to repeat: it is filed once."""
    with SessionLocal() as db:
        payload = take_payload(db, file_id)
    if payload is None:
        return False
    if FINALIZE in payload:
        from app.tasks.finalize_document_storage import finalize_document_storage

        finalize_document_storage.delay(**payload[FINALIZE], file_id=file_id, checked=True)
    elif DELIVER_TO in payload:
        _deliver(file_id, payload[DELIVER_TO])
    else:
        file_letter(file_id=file_id, **payload)
    with SessionLocal() as db:
        forget_payload(db, file_id)
    return True


@celery.task(name="app.tasks.duplicate_check.check_tribe_post", soft_time_limit=300, time_limit=360)
def check_tribe_post(file_id: int, people: list[str]) -> bool:
    """Compare a letter with the archive of the person who was just chosen for it, then deliver it to *people*.

    Returns whether it waits for an answer instead.
    """
    if hold_tribe_post(file_id, {DELIVER_TO: people}):
        return True
    _deliver(file_id, people)
    return False


def _deliver(file_id: int, people: list[str]) -> None:
    from app.api.tribe_inbox import _deliver_now

    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        if record is not None:
            _deliver_now(record, people)


@celery.task(name="app.tasks.duplicate_check.tend_duplicates", soft_time_limit=840, time_limit=900)
def tend_duplicates() -> dict[str, int]:
    """Let go of documents that wait for nothing, and read documents that the check does not know yet.

    Safe to repeat. The first runs after the check is switched on read the whole archive.
    """
    with SessionLocal() as db:
        counts = {"released": release_lonely(db)}
        for file_id in undelivered(db):
            file_held_document.delay(file_id)
        counts["read"] = index_archive(db, _INDEX_SECONDS) if settings.duplicate_check_enabled else 0
        counts["looked_at"] = index_looks(db, _LOOK_SECONDS) if settings.duplicate_check_enabled else 0
    if any(counts.values()):
        logger.info("Duplicate check: %s", counts)
    return counts
