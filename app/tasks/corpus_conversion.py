"""Conversion pass for index-first Dropbox documents that are not PDFs or images.

The first pass of an index-first true-up reads embedded PDF text only. This pass turns Office, text, HTML and
Markdown files into a temporary PDF, reads its text and hands it to the vector index. It never changes the source
object or the stored original, and it skips metadata extraction and storage destinations.
"""

import logging
import os
import shutil
import tempfile
import uuid

from pypdf.errors import DeprecationError, PyPdfError

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import DropboxImportObject, FileRecord, UserIntegration
from app.tasks.convert_to_pdf import PermanentConversionError, render_pdf
from app.tasks.dropbox_corpus_import import (
    _claim_deferred_state,
    _deferred_ocr_enabled,
    _set_deferred_ocr_state,
    _source_config,
)
from app.tasks.process_document import _extract_text_with_poppler, _read_document_pdf
from app.tasks.process_with_ocr import _complete_index_only_ocr, process_with_ocr
from app.tasks.retry_config import BaseTaskWithRetry
from app.utils import log_task_progress, remove_nul_bytes

logger = logging.getLogger(__name__)

_STEP = "convert_to_pdf"


def _record_state(imported_id: int, state: str, error: str | None = None) -> None:
    """Persist the ledger state of one corpus document."""
    with SessionLocal() as db:
        imported = db.query(DropboxImportObject).filter(DropboxImportObject.id == imported_id).first()
        if imported:
            _set_deferred_ocr_state(db, imported, state, error)
            db.commit()


def _fail(imported_id: int, file_id: int, source_task_id: str, reason: str) -> dict:
    """Keep an explicit failure that a person can act on and retry."""
    _record_state(imported_id, "conversion_failed", reason)
    log_task_progress(source_task_id, _STEP, "failure", "Corpus conversion failed", file_id=file_id, detail=reason)
    return {"status": "failed", "file_id": file_id, "detail": reason}


def _read_text(pdf_path: str) -> str:
    """Read the text of a converted PDF, with Poppler for files pypdf cannot decode."""
    try:
        text = _read_document_pdf(pdf_path, None, "extract")
    except (PyPdfError, DeprecationError):
        text = _extract_text_with_poppler(pdf_path) or ""
    return remove_nul_bytes(text).strip()


def _source_allows_ocr(integration_id: int) -> bool:
    """Return whether the source reads scanned pages; a converted document can consist of pictures only."""
    with SessionLocal() as db:
        integration = db.query(UserIntegration).filter(UserIntegration.id == integration_id).first()
        config = _source_config(integration)
    return _deferred_ocr_enabled(config, index_only=True)


def _queue_ocr(imported_id: int, file_id: int, source_task_id: str, pdf_path: str) -> dict:
    """Send a converted document without text to the OCR-only pass."""
    staged_name = f"corpus_ocr_{imported_id}_{uuid.uuid4().hex}.pdf"
    staged_path = os.path.join(settings.workdir, "tmp", staged_name)
    shutil.copy2(pdf_path, staged_path)
    _record_state(imported_id, "ocr_queued")
    try:
        process_with_ocr.apply_async(
            args=[staged_name, file_id],
            kwargs={"index_only": True, "source_task_id": source_task_id},
            priority=settings.corpus_backfill_task_priority,
        )
    except Exception:
        os.remove(staged_path)
        raise
    return {"status": "queued_for_ocr", "file_id": file_id}


# The limits end a conversion before the coordinator considers it abandoned.
@celery.task(
    base=BaseTaskWithRetry,
    bind=True,
    name="convert_corpus_document",
    soft_time_limit=600,
    time_limit=660,
)
def convert_corpus_document(self, file_id: int, imported_id: int) -> dict:
    """Convert one corpus document, read its text and queue it for the vector index.

    Args:
        file_id: The document's file record. The task base class checks its owner before this runs.
        imported_id: Its row in the Dropbox import ledger.
    """
    with SessionLocal() as db:
        imported = db.query(DropboxImportObject).filter(DropboxImportObject.id == imported_id).first()
        if imported is None or not any(
            _claim_deferred_state(db, imported, ready, "converting")
            for ready in ("conversion_queued", "conversion_retrying")
        ):
            return {"status": "skipped", "detail": "Document is not waiting for a conversion"}
        source_task_id = str(imported.task_id)
        integration_id = int(imported.integration_id)
        remote_name = os.path.basename(str(imported.remote_path))
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        source_path = str(record.original_file_path or "") if record else ""
        filename = str(record.original_filename or remote_name) if record else remote_name

    if not source_path or not os.path.exists(source_path):
        return _fail(imported_id, file_id, source_task_id, "Original corpus file is unavailable")

    tmp_root = os.path.join(settings.workdir, "tmp")
    os.makedirs(tmp_root, exist_ok=True)
    # A private folder: the Markdown route writes a helper file next to its input.
    workspace = tempfile.mkdtemp(prefix=f"corpus_convert_{imported_id}_", dir=tmp_root)
    try:
        extension = os.path.splitext(filename)[1].lower()
        copy_path = os.path.join(workspace, f"source{extension}")
        pdf_path = os.path.join(workspace, "converted.pdf")
        shutil.copyfile(source_path, copy_path)
        try:
            render_pdf(copy_path, f"source{extension}", pdf_path)
        except PermanentConversionError as exc:
            return _fail(imported_id, file_id, source_task_id, f"Conversion to PDF was refused: {exc}")
        log_task_progress(source_task_id, _STEP, "success", "Converted for the vector index", file_id=file_id)

        text = _read_text(pdf_path)
        if not text:
            if _source_allows_ocr(integration_id):
                return _queue_ocr(imported_id, file_id, source_task_id, pdf_path)
            return _fail(imported_id, file_id, source_task_id, "The converted document has no text and OCR is off")
        return _complete_index_only_ocr(
            file_id=file_id,
            source_task_id=source_task_id,
            filename=filename,
            extracted_text=text,
            providers_used=["conversion"],
            tmp_file_path=pdf_path,
            searchable_pdf_path=None,
        )
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            _fail(
                imported_id, file_id, source_task_id, f"Conversion failed after several attempts ({type(exc).__name__})"
            )
        else:
            _record_state(imported_id, "conversion_retrying", type(exc).__name__)
        raise
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
