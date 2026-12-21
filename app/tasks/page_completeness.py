"""Check the page numbering of a new document and find the scan it replaces (#1399)."""

import logging
import os

from celery.exceptions import SoftTimeLimitExceeded
from pypdf.errors import PyPdfError

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord
from app.utils.document_boundaries import extract_page_texts
from app.utils.page_completeness import (
    check_completeness,
    find_superseded,
    mark_superseded,
    store_completeness,
)

logger = logging.getLogger(__name__)


def pdf_path(record: FileRecord) -> str | None:
    """Return the processed PDF of *record* inside the workdir, or ``None``."""
    workdir = os.path.realpath(settings.workdir)
    for candidate in (record.processed_file_path, record.original_file_path):
        if not candidate or not str(candidate).lower().endswith(".pdf"):
            continue
        path = os.path.realpath(candidate)
        if path.startswith(workdir + os.sep) and os.path.exists(path):
            return path
    return None


@celery.task(name="check_page_completeness", soft_time_limit=120, time_limit=150)
def check_page_completeness(file_id: int) -> dict:
    """Mark *file_id* as complete, incomplete or unknown and supersede what it replaces.

    Running it twice gives the same result: the verdict is recomputed from the
    PDF and a file that is already superseded is not marked again.
    """
    if not settings.page_completeness_check_enabled:
        return {"status": "disabled"}
    with SessionLocal() as db:
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if not record or record.is_duplicate:
            return {"status": "skipped"}
        path = pdf_path(record)
        if not path:
            return {"status": "skipped", "detail": "no_pdf"}
        db.commit()  # end the read transaction while the PDF is read
        try:
            result = check_completeness(extract_page_texts(path))
        except (ValueError, FileNotFoundError) as exc:
            return {"status": "skipped", "detail": str(exc)[:80]}
        except PyPdfError as exc:  # broken or truncated PDF: nothing to check
            return {"status": "skipped", "detail": f"unreadable_pdf:{type(exc).__name__}"}
        except SoftTimeLimitExceeded:
            logger.warning("Page completeness check for file %s ran out of time", file_id)
            return {"status": "skipped", "detail": "time_limit"}
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if not record:
            return {"status": "skipped"}
        store_completeness(record, result)
        superseded: list[int] = []
        if settings.rescan_supersede_enabled:
            for old, reason in find_superseded(db, record):
                mark_superseded(db, old, record, reason)
                superseded.append(old.id)
        owner_id = record.owner_id
        db.commit()
    if superseded:
        from app.utils.start_page import invalidate_attention_counts

        invalidate_attention_counts(owner_id)
    return {"status": result.status, "missing_pages": result.missing_pages, "superseded": superseded}
