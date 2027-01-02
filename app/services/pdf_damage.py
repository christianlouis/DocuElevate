"""Tell readers of a document that pages were lost before it reached DocuElevate."""

from typing import Any

from sqlalchemy.orm import Session

from app.models import FileProcessingStep, FileRecord, ProcessingLog
from app.utils.pdf_repair import rescued_pages

_STEP = "repair_pdf"


def damage_of(db: Session, record: FileRecord) -> dict[str, Any] | None:
    """Return the rescued and the former page count of a PDF whose end is missing, or None for every other document.

    The caller has checked that the person may read *record*. The counts come from the processing log and are None
    once the log was cleaned up.
    """
    step = (
        db.query(FileProcessingStep.status)
        .filter(FileProcessingStep.file_id == record.id, FileProcessingStep.step_name == _STEP)
        .first()
    )
    if step is None or step.status != "warning":
        return None
    log = (
        db.query(ProcessingLog.detail)
        .filter(ProcessingLog.file_id == record.id, ProcessingLog.step_name == _STEP, ProcessingLog.status == "warning")
        .order_by(ProcessingLog.id.desc())
        .first()
    )
    pages, expected = rescued_pages(log.detail if log else None)
    return {"pages": pages, "expected": expected}
