"""Background work for signed documents: look the issuers up, replace delivered copies (#2068), read the signatures."""

from __future__ import annotations

import logging
from typing import Any

from app.celery_app import celery
from app.database import SessionLocal
from app.services import document_signatures, signed_letter
from app.tasks.retry_config import UploadTaskWithRetry
from app.utils import text_layer_backfill as copies

logger = logging.getLogger(__name__)


def start(draft_id: int, file_id: int) -> None:
    """Queue the work after a signed version was taken or taken back."""
    check_signed_letter.delay(draft_id)
    read_signatures.delay(file_id)
    for integration_id in copies.open_destinations(file_id):
        replace_signed_copy.delay(file_id, integration_id)


@celery.task(soft_time_limit=180, time_limit=200, max_retries=0)
def check_signed_letter(draft_id: int) -> None:
    """Ask the trusted lists of the European Union about the issuers."""
    with SessionLocal() as db:
        signed_letter.look_up(db, draft_id)


@celery.task(soft_time_limit=180, time_limit=200, max_retries=0)
def read_signatures(file_id: int) -> None:
    """Read who signed a document and of what level each signature is."""
    with SessionLocal() as db:
        document_signatures.note(db, file_id)


@celery.task(base=UploadTaskWithRetry, bind=True, soft_time_limit=900, time_limit=960)
def replace_signed_copy(self: Any, file_id: int, integration_id: int) -> str:
    """Replace one delivered copy where it is still the one DocuElevate delivered. Never creates a second one."""
    result = copies.replace_at_destination(file_id, integration_id)
    logger.info("[signed-letter] file %s at destination %s: %s", file_id, integration_id, result)
    return result
