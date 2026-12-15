"""Split a new stack scan into one file per document before it is processed (#1355).

``process_document`` hands a new multi-page PDF to :func:`split_incoming_document`
when ``SPLIT_ON_INGEST_ENABLED`` is on. The task runs the same check as the dry
run (rules, page OCR, AI). When it finds several documents with enough
confidence (``SPLIT_ON_INGEST_MIN_CONFIDENCE``), it writes one PDF per document and queues each as a new upload
linked to the scan by ``split_parent_id``. The scan itself keeps its immutable
original but gets no metadata and no delivery. In every other case (one
document, unclear, error) the scan continues through the normal pipeline in one
piece, so nothing is lost.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone

from celery.exceptions import SoftTimeLimitExceeded

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileProcessingStep, FileRecord
from app.tasks.document_split import STATUS_NEEDS_REVIEW, STATUS_PROPOSED, analyse_pdf, store_proposal
from app.utils.filename_utils import sanitize_filename
from app.utils.logging import log_task_progress

logger = logging.getLogger(__name__)

STATUS_APPLIED = "applied"


def write_parts(pdf_path: str, parts: list[tuple[int, int]], out_dir: str, stem: str) -> list[tuple[str, str]]:
    """Write one PDF per ``(first, last)`` page range (0-based, inclusive).

    Returns ``(path, filename)`` pairs in document order.
    """
    from pypdf import PdfWriter

    from app.utils.pdf_security import open_pdf_reader

    os.makedirs(out_dir, exist_ok=True)
    safe_stem = sanitize_filename(stem) or "scan"
    written: list[tuple[str, str]] = []
    with open(pdf_path, "rb") as fh:
        reader = open_pdf_reader(fh)
        total = len(parts)
        for index, (first, last) in enumerate(parts, start=1):
            writer = PdfWriter()
            for page in range(first, last + 1):
                writer.add_page(reader.pages[page])
            name = f"{safe_stem}_part{index:02d}of{total:02d}.pdf"
            path = os.path.join(out_dir, name)
            with open(path, "wb") as out:
                writer.write(out)
            written.append((path, name))
    return written


def _parts_from_values(values: dict) -> list[tuple[int, int]]:
    data = json.loads(values.get("parts") or "{}")
    return [(int(p["start_page"]), int(p["end_page"])) for p in data.get("parts", [])]


def _close_parent_steps(db, file_id: int, message: str) -> None:
    now = datetime.now(timezone.utc)
    steps = (
        db.query(FileProcessingStep)
        .filter(
            FileProcessingStep.file_id == file_id,
            FileProcessingStep.status.in_(("pending", "in_progress")),
        )
        .all()
    )
    for step in steps:
        step.status = "skipped"
        step.error_message = message
        step.completed_at = now


def _continue_in_one_piece(record_id: int, path: str, name: str | None, owner_id, source_integration_id) -> None:
    from app.tasks.process_document import process_document

    process_document.delay(
        path,
        name,
        file_id=record_id,
        owner_id=owner_id,
        source_integration_id=source_integration_id,
        split_checked=True,
    )


@celery.task(name="split_incoming_document", bind=True, soft_time_limit=900, time_limit=960)
def split_incoming_document(
    self,
    file_id: int,
    owner_id: str | None = None,
    source_integration_id: int | None = None,
) -> dict:
    """Split the new scan *file_id* into documents, or let it continue in one piece."""
    task_id = self.request.id
    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        if record is None or not record.original_file_path or not os.path.exists(record.original_file_path):
            logger.warning("Split on ingest: file_id=%s has no original to split", file_id)
            return {"status": "missing", "file_id": file_id}
        path = record.original_file_path
        name = record.original_filename

    log_task_progress(task_id, "split_document", "in_progress", "Checking for several documents", file_id=file_id)
    try:
        values = analyse_pdf(path, file_id=file_id, ai_votes=int(getattr(settings, "split_on_ingest_ai_votes", 2)))
    except SoftTimeLimitExceeded:
        values = {"status": "error", "detail": "time_limit"}
    except Exception as exc:  # noqa: BLE001 - never lose the scan because the check failed
        logger.warning("Split on ingest failed for file_id=%s: %s", file_id, type(exc).__name__)
        values = {"status": "error", "detail": type(exc).__name__}

    parts = _parts_from_values(values) if values.get("status") == STATUS_PROPOSED else []
    min_confidence = float(getattr(settings, "split_on_ingest_min_confidence", 0.6))
    if len(parts) >= 2 and float(values.get("confidence") or 0.0) < min_confidence:
        # Too unsure to cut the scan on its own: keep it whole and leave the proposal for review.
        values = {**values, "status": STATUS_NEEDS_REVIEW, "detail": f"below_ingest_threshold:{values.get('detail')}"}
        parts = []
    if len(parts) < 2:
        with SessionLocal() as db:
            store_proposal(db, file_id, values)
            db.commit()
        log_task_progress(
            task_id,
            "split_document",
            "success",
            "One document, processing in one piece",
            file_id=file_id,
            detail=f"status={values.get('status')} detail={values.get('detail')}",
        )
        _continue_in_one_piece(file_id, path, name, owner_id, source_integration_id)
        return {"status": "single", "file_id": file_id, "check": values.get("status")}

    out_dir = os.path.join(settings.workdir, "tmp", f"split-{uuid.uuid4().hex}")
    stem = os.path.splitext(name or os.path.basename(path))[0]
    try:
        written = write_parts(path, parts, out_dir, stem)
    except Exception as exc:  # noqa: BLE001 - fall back to one piece
        logger.warning("Writing split parts failed for file_id=%s: %s", file_id, type(exc).__name__)
        values = {**values, "status": "needs_review", "detail": f"write_failed:{type(exc).__name__}"}
        with SessionLocal() as db:
            store_proposal(db, file_id, values)
            db.commit()
        _continue_in_one_piece(file_id, path, name, owner_id, source_integration_id)
        return {"status": "single", "file_id": file_id, "check": "write_failed"}

    message = f"Split into {len(written)} documents"
    with SessionLocal() as db:
        store_proposal(db, file_id, {**values, "status": STATUS_APPLIED})
        _close_parent_steps(db, file_id, message)
        db.commit()
    log_task_progress(task_id, "split_document", "success", message, file_id=file_id)

    from app.tasks.process_document import process_document

    for part_path, part_name in written:
        process_document.delay(
            part_path,
            part_name,
            owner_id=owner_id,
            source_integration_id=source_integration_id,
            split_parent_id=file_id,
        )
    return {"status": STATUS_APPLIED, "file_id": file_id, "parts": len(written)}
