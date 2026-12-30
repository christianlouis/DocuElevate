"""Write corrected lines into the hidden text of a scan and everywhere the text is used (#2088)."""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord
from app.tasks.embed_metadata_into_pdf import ARCHIVE_STAMP_WAIT, _write_pdf_metadata
from app.tasks.signed_letters import replace_signed_copy
from app.utils import archive_pdf, document_versions, log_task_progress
from app.utils import text_layer_backfill as copies
from app.utils.file_metadata import stored_metadata
from app.utils.i18n import translate
from app.utils.page_turns import stored_edits
from app.utils.signed_pdf import is_signed
from app.utils.text_corrections import apply_corrections, settle, stored_corrections, to_json

logger = logging.getLogger(__name__)

STEP = "correct_text"


def apply_stored(filename: str, text: str, file_id: int | None, task_id: str) -> str:
    """Correct the working copy of a processing run again, because it was read from the original. Never raises."""
    if file_id is None:
        return text
    try:
        with SessionLocal() as db:
            record = db.query(FileRecord).filter_by(id=file_id).first()
            corrections = [one for one in stored_corrections(record) if one.old != one.new]
            if not corrections:
                return text
            edits, before = stored_edits(record), record.text_corrections
        path = Path(filename) if os.path.isabs(filename) else Path(settings.workdir, "tmp", filename)
        # The working copy of a run may be written to; anything else belongs to somebody.
        if not path.resolve().is_relative_to(Path(settings.workdir, "tmp").resolve()) or is_signed(path):
            return text
        text, lost = apply_corrections(str(path), text, [one.plain for one in corrections], edits)
        with SessionLocal() as db:
            record = db.query(FileRecord).filter_by(id=file_id).with_for_update().first()
            if record is not None and record.text_corrections == before:
                record.text_corrections = to_json(settle(corrections, lost))
                db.commit()
    except Exception as exc:
        logger.warning("[%s] Could not correct the text of file %s (%s)", task_id, file_id, type(exc).__name__)
        log_task_progress(task_id, STEP, "skipped", translate("correct_text.log_failed"), file_id=file_id)
        return text
    log_task_progress(
        task_id,
        STEP,
        "success",
        translate("correct_text.log_lost" if lost else "correct_text.log_done"),
        file_id=file_id,
    )
    return text


@celery.task(bind=True, soft_time_limit=540, time_limit=600, max_retries=0, acks_late=True)
def write_corrected_text(self: Any, file_id: int) -> str:
    """Give the filed PDF the corrected text, and the search as well. Repeating it changes nothing more."""
    with SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id).first()
        path = copies.processed_pdf(record) if record is not None else None
        if record is None or record.deleted_at is not None or path is None or is_signed(path):
            return "skipped"
        corrections, edits = stored_corrections(record), stored_edits(record)
        waiting = [one for one in corrections if one.present is not None]
        if not waiting:
            return "unchanged"
        wanted, before = record.text_corrections, record.ocr_text or ""
        details = stored_metadata(record)
        stat = path.stat()
    with tempfile.TemporaryDirectory(prefix="correct-", dir=path.parent) as folder:
        work = Path(folder, "work.pdf")
        # Without the time stamp inside, which would no longer fit.
        _write_pdf_metadata(str(path), str(work), details)
        plain = work.read_bytes()
        text, missing = apply_corrections(str(work), before, [one.waiting for one in waiting], edits)
        written = work.read_bytes() != plain
        if written and archive_pdf.enabled():
            done, note = archive_pdf.archive_in_place(work, wait=ARCHIVE_STAMP_WAIT)
            logger.info("[%s] Corrected PDF of file %s: %s", self.request.id, file_id, note if done else "ordinary PDF")
        with SessionLocal() as db:
            record = db.query(FileRecord).filter_by(id=file_id).with_for_update().first()
            now = copies.processed_pdf(record) if record is not None else None
            changed = now != path or path.stat().st_mtime_ns != stat.st_mtime_ns or path.stat().st_ino != stat.st_ino
            if record is None or changed or (record.ocr_text or "") != before:
                # A processing run was faster. It applies the corrections itself.
                return "processed_again"
            gone = {(one.page, one.box, one.new) for one in missing}
            lost = [one for one in corrections if one.lost or (one.page, one.box, one.new) in gone]
            settled = settle(corrections, lost)
            if record.text_corrections == wanted:
                record.text_corrections = to_json(settled)
            record.ocr_text = text
            if written:
                step = document_versions.text_step(settled)
                copies.put_processed(db, file_id, path, work.read_bytes(), step, made_by=record.text_corrections_by)
            db.commit()
    refresh_search(file_id)
    for integration_id in copies.open_destinations(file_id):
        replace_signed_copy.delay(file_id, integration_id)
    return "corrected" if written else "text_only"


def refresh_search(file_id: int) -> None:
    """Let both searches find the text as it is now."""
    from app.tasks.compute_embedding import compute_document_embedding
    from app.utils.meilisearch_client import index_document

    with SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id).first()
        if record is None:
            return
        record.embedding = None
        db.commit()
        if not isinstance(record.superseded_by_id, int):
            index_document(record, record.ocr_text or "", stored_metadata(record))
    compute_document_embedding.delay(file_id)


@celery.task(soft_time_limit=120, time_limit=150, max_retries=0)
def refresh_search_of(file_id: int) -> None:
    """Refresh the searches after a person went back to an earlier version."""
    refresh_search(file_id)
