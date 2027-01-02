#!/usr/bin/env python3

from __future__ import annotations

import json
import logging
import mimetypes
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pypdf.errors import DeprecationError, FileNotDecryptedError, LimitReachedError, PdfReadError

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import (
    DocumentIntake,
    DropboxImportObject,
    FileRecord,
    IntegrationDirection,
    Pipeline,
    PipelineStep,
    ProcessingLog,
    UserIntegration,
)
from app.services.account_deletion import DeletionBlocked, assert_account_active
from app.tasks.clean_scan_pages import clean_scan_pages
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt
from app.tasks.process_with_ocr import process_with_ocr
from app.tasks.retry_config import BaseTaskWithRetry, mark_bulk_processing, mark_bulk_terminal_failure
from app.utils import (
    document_versions,
    get_unique_filepath_with_counter,
    hash_file,
    log_task_progress,
    received_files,
    remove_nul_bytes,
    sanitize_filename,
    sent_files,
)
from app.utils.ai_quality import quality_kwargs
from app.utils.allowed_types import ALLOWED_EXTENSIONS
from app.utils.file_kind import PDF, UNKNOWN, conversion_extension, detect_content_type
from app.utils.i18n import translate
from app.utils.page_turns import PageEdits, apply_edits, stored_edits
from app.utils.pdf_repair import PdfWithoutPagesError, decode_base64_pdf, is_readable_pdf, repair_pdf
from app.utils.pdf_security import (
    EMPTY_PDF_ERROR_CODE,
    EMPTY_PDF_MESSAGE,
    ENCRYPTED_PDF_ERROR_CODE,
    ENCRYPTED_PDF_MESSAGE,
    INVALID_PDF_ERROR_CODE,
    INVALID_PDF_MESSAGE,
    NOT_A_PDF_ERROR_CODE,
    NOT_A_PDF_MESSAGE,
    PDF_PARSER_LIMIT_ERROR_CODE,
    PDF_PARSER_LIMIT_MESSAGE,
    XML_PDF_ERROR_CODE,
    XML_PDF_MESSAGE,
    ZIP_PDF_ERROR_CODE,
    ZIP_PDF_MESSAGE,
    EncryptedPdfPasswordRequiredError,
    classify_pdf_input,
    is_not_a_pdf,
    mislabelled_pdf_kind,
    open_pdf_reader,
    protection_summary,
)
from app.utils.pdf_unlock import UNLOCKED_SUFFIX, try_saved_passwords
from app.utils.relink_files import archive_original
from app.utils.routing_engine import evaluate_pre_processing_routing_rules
from app.utils.signed_pdf import is_signed
from app.utils.step_manager import close_old_conversion_failure, initialize_file_steps
from app.utils.text_quality import TextSource, check_text_quality, detect_pdf_text_source
from app.utils.text_repair import completed_repair_source
from app.utils.tribe_usage import book_document, count_pages
from app.utils.workflow_plan import snapshot_workflow_plan, workflow_stage_keys

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_POPPLER_TEXT_MAX_BYTES = 50 * 1024 * 1024
_POPPLER_TIMEOUT_SECONDS = 30
# Log step that links a new record to the task that created it.
_RECORD_CREATED_STEP = "create_file_record"
_STRICT_PDF_VALIDATOR = (
    "import pikepdf, sys; "
    "pdf = pikepdf.Pdf.open(sys.argv[1], attempt_recovery=False); "
    "sys.exit(bool(pdf.is_encrypted or pdf.check_pdf_syntax()))"
)


def _extract_text_with_poppler(
    pdf_path: str,
    *,
    timeout: float = _POPPLER_TIMEOUT_SECONDS,
    require_clean_diagnostics: bool = False,
) -> str | None:
    """Use bounded local Poppler extraction as a fallback for pypdf."""
    try:
        with tempfile.TemporaryDirectory(prefix="docuelevate-pdf-text-") as temp_dir:
            output_path = os.path.join(temp_dir, "extracted.txt")
            extraction = subprocess.run(  # noqa: S603
                ["pdftotext", "-enc", "UTF-8", pdf_path, output_path],  # noqa: S607
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE if require_clean_diagnostics else subprocess.DEVNULL,
                check=not require_clean_diagnostics,
                timeout=timeout,
            )
            if require_clean_diagnostics and (extraction.returncode != 0 or extraction.stderr):
                return None
            if not os.path.isfile(output_path) or os.path.getsize(output_path) > _POPPLER_TEXT_MAX_BYTES:
                return None
            with open(output_path, encoding="utf-8", errors="replace") as extracted_file:
                extracted_text = extracted_file.read()
            return extracted_text if extracted_text.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def _extract_text_with_strict_pdf_fallback(pdf_path: str) -> str | None:
    """Recover text only when pikepdf and Poppler both validate cleanly."""
    try:
        with open(pdf_path, "rb") as source:
            prefix = source.read(1024).lower()
            source.seek(0)
            classification = classify_pdf_input(source)
        if b"%pdf-" not in prefix or classification is not None:
            return None

        deadline = time.monotonic() + _POPPLER_TIMEOUT_SECONDS
        validation = subprocess.run(  # noqa: S603
            [sys.executable, "-c", _STRICT_PDF_VALIDATOR, pdf_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
            timeout=_POPPLER_TIMEOUT_SECONDS,
        )
        if validation.returncode != 0 or validation.stderr:
            return None

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        return _extract_text_with_poppler(
            pdf_path,
            timeout=remaining,
            require_clean_diagnostics=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _stop_unreadable_pdf(task_id: str, file_id: int, pdf_path: str, diagnostic: str | None) -> dict[str, object]:
    """Close a PDF that cannot be read or repaired, and say what the file really is."""
    if _opens_without_pages(pdf_path):
        return _mark_invalid_pdf(task_id, file_id, error_code=EMPTY_PDF_ERROR_CODE, message=EMPTY_PDF_MESSAGE)
    if is_not_a_pdf(pdf_path):
        return _mark_invalid_pdf(
            task_id, file_id, diagnostic=diagnostic, error_code=NOT_A_PDF_ERROR_CODE, message=NOT_A_PDF_MESSAGE
        )
    return _mark_invalid_pdf(task_id, file_id, diagnostic=diagnostic)


def _extract_text_from_damaged_pages(pdf_path: str) -> str | None:
    """Return what Poppler reads from a PDF that opens but has damaged page contents, or None when it does not open.

    An empty text means that the pages have to be read by text recognition, which sees what a PDF viewer shows.
    """
    if not is_readable_pdf(pdf_path):
        return None
    return _extract_text_with_poppler(pdf_path) or ""


def _try_repair_pdf(task_id: str, file_id: int, pdf_path: str) -> bool:
    """Give an unreadable PDF one local repair attempt; the immutable original is never touched."""
    log_task_progress(task_id, "repair_pdf", "in_progress", "PDF unreadable, trying one repair", file_id=file_id)
    try:
        repair = repair_pdf(pdf_path)
    except PdfWithoutPagesError:
        repair = None
    if repair is None:
        log_task_progress(
            task_id, "repair_pdf", "failure", "PDF could not be repaired", file_id=file_id, detail="repair_failed"
        )
        return False
    logger.info("[%s] Repaired unreadable PDF with %s", task_id, repair.detail)
    if repair.incomplete:
        # The document page reads this: what is filed is not the whole document.
        message = f"Saved {repair.pages} pages of a PDF whose end is missing"
        log_task_progress(task_id, "repair_pdf", "warning", message, file_id=file_id, detail=repair.detail)
        return True
    log_task_progress(
        task_id, "repair_pdf", "success", f"PDF repaired ({repair.method})", file_id=file_id, detail=repair.detail
    )
    return True


def _opens_without_pages(pdf_path: str) -> bool:
    """Return whether the PDF can be opened but has no page. Text recognition would only fail on it."""
    try:
        with open(pdf_path, "rb") as fh:
            return len(open_pdf_reader(fh).pages) == 0
    except Exception:  # noqa: BLE001 - the normal pipeline reports unreadable PDFs
        return False


def _pdf_page_count(pdf_path: str) -> int:
    """Return the page count of *pdf_path*, or 0 when it cannot be read."""
    try:
        with open(pdf_path, "rb") as fh:
            return len(open_pdf_reader(fh).pages)
    except Exception:  # noqa: BLE001 - the normal pipeline reports unreadable PDFs
        return 0


def _read_document_pdf(path: str, owner: str | None, mode: Literal["validate", "check", "extract"]) -> str:
    """Reopen the working copy once if an owner password unlocked it during this task."""

    def read() -> str:
        with open(path, "rb") as file:
            reader = open_pdf_reader(file)
            if mode == "validate":
                return ""
            if mode == "check":
                return next((text for page in reader.pages if (text := page.extract_text().strip())), "")
            return "".join(page.extract_text() + "\n" for page in reader.pages)

    try:
        return read()
    except (EncryptedPdfPasswordRequiredError, FileNotDecryptedError):
        with SessionLocal() as db:
            if try_saved_passwords(db, owner, path) is None:
                raise
    return read()


def _mark_encrypted_pdf_password_required(task_id: str, file_id: int, error: Exception) -> dict[str, object]:
    """Stop processing safely and persist an actionable encrypted-PDF state."""
    with SessionLocal() as db:
        _set_index_first_source_state(db, task_id, "failed", ENCRYPTED_PDF_MESSAGE)
        code = error.protection if isinstance(error, EncryptedPdfPasswordRequiredError) else None
        db.add(
            ProcessingLog(
                file_id=file_id,
                task_id=task_id,
                step_name="pdf_protection",
                status="skipped",
                detail=code if protection_summary(code) else None,
            )
        )
        db.commit()

    log_task_progress(
        task_id,
        "check_text",
        "failure",
        ENCRYPTED_PDF_MESSAGE,
        file_id=file_id,
        detail=ENCRYPTED_PDF_ERROR_CODE,
    )
    for step_name in ("extract_text", "process_with_ocr"):
        log_task_progress(
            task_id,
            step_name,
            "skipped",
            "Skipped because the PDF requires a password",
            file_id=file_id,
            detail=ENCRYPTED_PDF_ERROR_CODE,
        )
    log_task_progress(
        task_id,
        "process_document",
        "failure",
        ENCRYPTED_PDF_MESSAGE,
        file_id=file_id,
        detail=ENCRYPTED_PDF_ERROR_CODE,
    )
    return {
        "status": "Password required",
        "error": ENCRYPTED_PDF_MESSAGE,
        "error_code": ENCRYPTED_PDF_ERROR_CODE,
        "file_id": file_id,
    }


def _mark_invalid_pdf(
    task_id: str,
    file_id: int,
    failed_step: str = "check_text",
    diagnostic: str | None = None,
    error_code: str = INVALID_PDF_ERROR_CODE,
    message: str = INVALID_PDF_MESSAGE,
) -> dict[str, object]:
    """Stop processing a malformed PDF while retaining its immutable source."""
    with SessionLocal() as db:
        _set_index_first_source_state(db, task_id, "failed", message)
        db.commit()

    detail = diagnostic or error_code
    log_task_progress(task_id, failed_step, "failure", message, file_id=file_id, detail=detail)
    skipped_steps = {
        "check_text": ("extract_text", "process_with_ocr"),
        "extract_text": ("process_with_ocr",),
    }.get(failed_step, ("extract_text", "process_with_ocr"))
    for step_name in skipped_steps:
        log_task_progress(
            task_id,
            step_name,
            "skipped",
            "Skipped because the PDF could not be processed",
            file_id=file_id,
            detail=detail,
        )
    log_task_progress(task_id, "process_document", "failure", message, file_id=file_id, detail=detail)
    mark_bulk_terminal_failure(file_id, message)
    return {
        "status": "Invalid PDF",
        "error": message,
        "error_code": error_code,
        "file_id": file_id,
    }


def _set_index_first_source_state(db: "Session", task_id: str, state: str, error: str | None = None) -> None:
    """Keep the durable Dropbox/intake ledgers aligned with index-first work."""
    intake = db.query(DocumentIntake).filter(DocumentIntake.task_id == task_id).first()
    if intake:
        intake.state = state
        intake.error = error
    imported = db.query(DropboxImportObject).filter(DropboxImportObject.task_id == task_id).first()
    if imported:
        imported.state = state


def _trusted_source_integration_id(
    db: "Session", task_id: str, owner_id: str | None, requested_id: int | None = None
) -> int | None:
    """Resolve source provenance through ingestion tasks or the import ledger.

    The delivery config must never be able to nominate its own source.  Dropbox
    corpus imports carry the integration relationship in
    ``DropboxImportObject``; verify ownership again before copying it onto the
    immutable file record.
    """
    if requested_id is not None:
        integration = (
            db.query(UserIntegration)
            .filter(
                UserIntegration.id == requested_id,
                UserIntegration.owner_id == owner_id,
                UserIntegration.direction == IntegrationDirection.SOURCE,
                UserIntegration.is_active.is_(True),
            )
            .first()
        )
        return integration.id if integration else None
    imported = db.query(DropboxImportObject).filter(DropboxImportObject.task_id == task_id).first()
    if not imported or imported.integration_id is None:
        return None
    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == imported.integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    return integration.id if integration else None


def _complete_index_first_document(
    *,
    task_id: str,
    file_id: int,
    extracted_text: str,
    original_filename: str,
    original_input_path: str,
    working_path: str,
) -> dict[str, object]:
    """Persist searchable text and hand the historical document to Qdrant."""
    cleaned_text = remove_nul_bytes(extracted_text).strip()
    if not cleaned_text:
        return _mark_index_first_pending(
            task_id,
            file_id,
            "No usable embedded text",
            original_input_path=original_input_path,
            working_path=working_path,
        )

    with SessionLocal() as db:
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if record is None:
            raise RuntimeError(f"Index-first FileRecord {file_id} disappeared")
        record.ocr_text = cleaned_text
        if not record.document_title:
            record.document_title = os.path.splitext(original_filename)[0]
        immutable_path = record.original_file_path or original_input_path
        record.local_filename = immutable_path
        _set_index_first_source_state(db, task_id, "indexing")
        db.commit()

    for step in ("extract_metadata_with_gpt", "embed_metadata_into_pdf", "finalize_document_storage"):
        log_task_progress(
            task_id,
            step,
            "skipped",
            "Index-first corpus backfill: document text goes directly to Qdrant",
            file_id=file_id,
        )

    from app.tasks.vector_index import index_document_vectors

    index_document_vectors.delay(file_id, source_task_id=task_id)
    log_task_progress(
        task_id,
        "process_document",
        "success",
        "Embedded text persisted; queued for vector indexing",
        file_id=file_id,
    )

    # An automatic unlock can have changed the immutable path since this task
    # began. Only finalize_document_storage may retire the protected source.
    for path in {working_path} if immutable_path.endswith(UNLOCKED_SUFFIX) else {original_input_path, working_path}:
        if path and path != immutable_path and os.path.exists(path):
            os.remove(path)
    return {"status": "Queued for vector indexing", "file_id": file_id, "text_chars": len(cleaned_text)}


def _mark_index_first_pending(
    task_id: str,
    file_id: int,
    reason: str,
    *,
    original_input_path: str | None = None,
    working_path: str | None = None,
    embedded_text_checked: bool = False,
) -> dict[str, object]:
    """Retain a corpus item for a later OCR/conversion pass without LLM work."""
    with SessionLocal() as db:
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        immutable_path = (record.original_file_path if record else None) or original_input_path
        if record and immutable_path:
            record.local_filename = immutable_path
        _set_index_first_source_state(db, task_id, "needs_ocr", reason)
        db.commit()
    if embedded_text_checked:
        log_task_progress(
            task_id,
            "check_text",
            "success",
            "No embedded text found; deferred to the corpus OCR pass",
            file_id=file_id,
        )
        log_task_progress(
            task_id,
            "extract_text",
            "skipped",
            "No embedded text available; deferred to the corpus OCR pass",
            file_id=file_id,
        )
    log_task_progress(
        task_id,
        "process_document",
        "skipped",
        f"Index-first corpus backfill deferred: {reason}",
        file_id=file_id,
    )
    for path in (
        {working_path} if (immutable_path or "").endswith(UNLOCKED_SUFFIX) else {original_input_path, working_path}
    ):
        if path and path != immutable_path and os.path.exists(path):
            os.remove(path)
    return {"status": "Index-first pending OCR", "file_id": file_id, "detail": reason}


def _get_pipeline_ocr_config(db: "Session", file_record: FileRecord, owner_id: str | None) -> dict[str, object]:
    """Look up runtime OCR overrides from the file's processing profile.

    Resolution order:
    1. Explicit pipeline assigned to the file (``file_record.pipeline_id``).
    2. User's own default pipeline (``owner_id``, ``is_default=True``).
    3. System default pipeline (``owner_id=NULL``, ``is_default=True``).

    Returns normalized OCR config. ``ocr_language`` is ``None`` when no
    override is configured or the profile uses ``auto``.
    """
    result: dict[str, object] = {"ocr_language": None, "force_cloud_ocr": False}
    pipeline = None

    if file_record.pipeline_id:
        pipeline = db.query(Pipeline).filter(Pipeline.id == file_record.pipeline_id).first()

    if pipeline is None and owner_id:
        pipeline = (
            db.query(Pipeline)
            .filter(
                Pipeline.owner_id == owner_id,
                Pipeline.is_default.is_(True),
                Pipeline.is_active.is_(True),
            )
            .first()
        )

    if pipeline is None:
        pipeline = (
            db.query(Pipeline)
            .filter(
                Pipeline.owner_id.is_(None),
                Pipeline.is_default.is_(True),
                Pipeline.is_active.is_(True),
            )
            .first()
        )

    if pipeline is None:
        return result

    ocr_step = (
        db.query(PipelineStep)
        .filter(
            PipelineStep.pipeline_id == pipeline.id,
            PipelineStep.step_type == "ocr",
            PipelineStep.enabled.is_(True),
        )
        .first()
    )

    if ocr_step is None or not ocr_step.config:
        return result

    try:
        step_config = json.loads(ocr_step.config)
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning(
            "Invalid OCR processing-profile config JSON for pipeline_id=%s, step_id=%s: %s",
            pipeline.id,
            ocr_step.id,
            exc,
        )
        return result

    if not isinstance(step_config, dict):
        logger.warning(
            "Invalid OCR processing-profile config for pipeline_id=%s, step_id=%s: expected object, got %s",
            pipeline.id,
            ocr_step.id,
            type(step_config).__name__,
        )
        return result

    lang = step_config.get("ocr_language")
    # "auto" is treated as no override
    result["ocr_language"] = lang if lang and lang != "auto" else None
    result["force_cloud_ocr"] = bool(step_config.get("force_cloud_ocr"))
    return result


def _dispatch_routed_webhook(file_record: FileRecord, task_id: str | None) -> None:
    """Dispatch routing metadata without letting webhook failures stop processing."""
    try:
        from app.utils.webhook import dispatch_webhook_event

        dispatch_webhook_event(
            "document.routed",
            {
                "file_id": file_record.id,
                "filename": file_record.original_filename,
                "pipeline_id": file_record.pipeline_id,
                "assignment_source": file_record.pipeline_assignment_source,
                "routing_rule_id": file_record.pipeline_routing_rule_id,
                "reason": file_record.pipeline_assignment_reason,
                "owner_id": file_record.owner_id,
            },
        )
    except Exception as webhook_exc:
        logger.warning("[%s] Failed to dispatch document.routed webhook: %s", task_id, webhook_exc)


def _get_pipeline_ocr_language(db: "Session", file_record: FileRecord, owner_id: str | None) -> str | None:
    """Return only the OCR language override from the selected processing profile."""
    config = _get_pipeline_ocr_config(db, file_record, owner_id)
    return config["ocr_language"] if isinstance(config["ocr_language"], str) else None


def _apply_pre_processing_routing(
    db: "Session",
    file_record: FileRecord,
    owner_id: str | None,
    task_id: str | None = None,
) -> None:
    """Assign a processing profile from routing rules known before OCR runs."""
    if file_record.pipeline_id is not None:
        if not file_record.pipeline_assignment_source:
            file_record.pipeline_assignment_source = "manual"
            file_record.pipeline_routing_rule_id = None
            file_record.pipeline_assignment_reason = "Processing profile was already assigned before ingestion routing"
        return

    decision = evaluate_pre_processing_routing_rules(db, owner_id, file_record)
    if decision is None:
        file_record.pipeline_assignment_source = "default"
        file_record.pipeline_routing_rule_id = None
        file_record.pipeline_assignment_reason = (
            "No pre-processing routing rule matched; using the owner or system default profile"
        )
        return

    file_record.pipeline_id = decision.pipeline.id
    file_record.pipeline_assignment_source = "routing_rule"
    file_record.pipeline_routing_rule_id = decision.rule.id
    file_record.pipeline_assignment_reason = (
        f"Matched pre-processing routing rule '{decision.rule.name}' on {decision.rule.field}"
    )

    logger.info(
        "[%s] Pre-processing routing matched rule_id=%s, pipeline_id=%s for file_id=%s",
        task_id or "-",
        decision.rule.id,
        decision.pipeline.id,
        file_record.id,
    )


def _link_conversion_log(db: "Session", conversion_task_id: str | None, file_id: int) -> None:
    """Attach the log of a preceding PDF conversion to the document it produced.

    A photo or Office file is converted before its record exists, so the conversion logged no
    ``file_id``. The upload operation only knows the id of that conversion task: with this link it
    can lead to the finished document.
    """
    if not conversion_task_id:
        return
    db.query(ProcessingLog).filter(
        ProcessingLog.task_id == conversion_task_id,
        ProcessingLog.step_name == "convert_to_pdf",
        ProcessingLog.file_id.is_(None),
    ).update({ProcessingLog.file_id: file_id}, synchronize_session=False)
    db.commit()


def _split_check_started(file_id: int | None) -> bool:
    """True when *file_id* already went through (or is inside) the split check, e.g. on an intake retry."""
    if file_id is None:
        return False
    from app.models import DocumentSplitProposal

    with SessionLocal() as db:
        return db.query(DocumentSplitProposal.id).filter(DocumentSplitProposal.file_id == file_id).first() is not None


def _record_of_earlier_attempt(db: "Session", request: Any) -> FileRecord | None:
    """Return the record an earlier, interrupted delivery of this same task already created.

    When a worker or its server is lost, Celery delivers the task again. Without this check
    the second run finds the record of the first one by its hash, files the document as a
    duplicate of itself, and the real record is never finished (#902).
    """
    if not request.id or not (request.retries or (request.delivery_info or {}).get("redelivered")):
        return None
    return (
        db.query(FileRecord)
        .join(ProcessingLog, ProcessingLog.file_id == FileRecord.id)
        .filter(ProcessingLog.task_id == request.id, ProcessingLog.step_name == _RECORD_CREATED_STEP)
        .order_by(ProcessingLog.id.asc())
        .first()
    )


def _original_of_earlier_attempt(request: Any) -> str | None:
    """Return the stored original when an interrupted attempt already removed the received file (#2170)."""
    with SessionLocal() as db:
        record = _record_of_earlier_attempt(db, request)
        if record is not None and record.is_duplicate:
            record = db.get(FileRecord, record.duplicate_of_id)
        return record.original_file_path if record is not None else None


def _remember_created_record(db: "Session", task_id: str | None, record: FileRecord, message: str) -> None:
    """Link the new record to this task in the transaction that creates it."""
    db.flush()
    db.add(
        ProcessingLog(
            task_id=task_id, file_id=record.id, step_name=_RECORD_CREATED_STEP, status="in_progress", message=message
        )
    )


def _with_parent_privacy(db, scope: dict, split_parent_id: int | None) -> dict:
    """Keep a part of a split scan as private, and as locked for AI, as the scan it was cut from."""
    parent = db.get(FileRecord, split_parent_id) if split_parent_id is not None else None
    if parent is None:
        return scope
    inherited = {name: True for name in ("is_private", "ai_source_locked") if getattr(parent, name)}
    return {**scope, **inherited}


def _edit_pages(task_id: str, file_id: int, pdf_path: str, edits: PageEdits) -> bool:
    """Make the pages of the working copy stand as a person chose. When that fails, it is processed as it is.

    Returns ``True`` when a useless text layer was removed.
    """
    try:
        dropped = apply_edits(pdf_path, edits)
    except Exception as exc:
        logger.warning("[%s] Could not change the pages of file %s (%s)", task_id, file_id, type(exc).__name__)
        log_task_progress(task_id, "turn_pages", "skipped", translate("turn_pages.log_skipped"), file_id=file_id)
        return False
    log_task_progress(
        task_id,
        "turn_pages",
        "success",
        translate("turn_pages.log_done"),
        file_id=file_id,
        detail=json.dumps({"turns": edits.turns} if edits.only_turned else edits.to_data()),
    )
    return dropped


def _starts_like_pdf(path: str) -> bool:
    """Tell from the content whether a file is a PDF, for names that hide it such as ``=?utf-8?Q?Offer.pdf?=``."""
    try:
        with open(path, "rb") as source:
            return source.read(5) == b"%PDF-"
    except OSError:
        return False


def _archive_missing_original(record: FileRecord, source: str) -> str | None:
    """Store *source* as the original of a reprocessed record that has none (#1914).

    Old records only point to a temporary copy, which is removed after processing. An input with another hash,
    such as a converted or unlocked PDF, is not the original and is never stored as one.
    """
    if record.original_file_path and os.path.exists(record.original_file_path):
        return None
    if hash_file(source) != record.filehash:
        return None
    return str(archive_original(Path(source), record))


@celery.task(base=BaseTaskWithRetry, bind=True)
def process_document(
    self,
    original_local_file: str,
    original_filename: str = None,
    file_id: int = None,
    force_cloud_ocr: bool = False,
    owner_id: str = None,
    index_only: bool = False,
    source_integration_id: int | None = None,
    split_parent_id: int | None = None,
    split_checked: bool = False,
    fresh_intake: bool = False,
    quality_level: str | None = None,
    recipient_sheet_id: str | None = None,
    source_filehash: str | None = None,
    filing_tribe_id: str | None = None,
    addressee_ids: list[str] | None = None,
    sent_file: str | None = None,
    convert_content: bool = False,
):
    """
    Process a document file and trigger appropriate text extraction.

    Args:
        original_local_file: Path to the file on disk
        original_filename: Optional original filename (if different from path basename)
        file_id: Optional existing file record ID. When provided, skips duplicate
                 detection and reuses the existing record (used for reprocessing).
        force_cloud_ocr: If True, forces OCR processing regardless of embedded
                         text quality. Used for re-processing and profile configuration.
        owner_id: Optional user identifier for multi-user mode. When provided, the
                  created FileRecord is associated with this user.
        index_only: Persist embedded text and queue Qdrant indexing without LLM
                    metadata or distribution. Intended for explicit corpus true-up.
        split_parent_id: Set when this file was cut out of a stack scan; links it to
                    that scan and skips the split check.
        split_checked: Skip the split check (the scan was already checked).
        fresh_intake: The record was created just before by an intake (IMAP, bulk upload),
                    so *file_id* is set but the file is still new and gets the split check.
        recipient_sheet_id: Separator sheet in front of this part of a stack scan. When the sheet
                    was printed for a person in the owner's Tribe, that person becomes a recipient
                    and gets a delivery copy (#1487).
        addressee_ids: Members of the owner's Tribe whom this part of a stack scan is addressed to, as the
                    owner confirmed it. They can read the document and get a delivery copy.
        source_filehash: SHA-256 of the file the user sent, when *original_local_file* is a PDF
                    converted from it. Used to recognise the same file when it is sent again.
        sent_file: The file the user sent, when *original_local_file* is a PDF converted from it. It is kept
                    next to the original and gets a time stamp of its own (#2107).
        convert_content: A person asked to turn the text or web page that hides under the name of a PDF into a
                    real one. Office files and images under that name are always converted.
        filing_tribe_id: Tribe the person uploaded the file to. The document moves there after its
                    privacy checks (#1844).

    Steps:
      1. Check if we have a FileRecord entry (via SHA-256 hash). If found, skip re-processing.
         (Skipped when file_id is provided for reprocessing.)
      2. If not found, insert a new DB row and continue with the pipeline:
         - Save immutable copy to /workdir/original
         - Copy file to /workdir/tmp for processing
         - Check for embedded text. If present, run local GPT extraction
         - Otherwise, queue Azure Document Intelligence processing
      3. If force_cloud_ocr is True, skip local text extraction and queue OCR
    """
    # Fall back to the configured default_owner_id when no explicit owner was provided
    default_owner_id = settings.default_owner_id
    if owner_id is None and isinstance(default_owner_id, str) and default_owner_id.strip():
        owner_id = default_owner_id

    if owner_id:
        with SessionLocal() as guard_db:
            try:
                assert_account_active(guard_db, owner_id)
            except DeletionBlocked:
                logger.info("[%s] ignoring queued work for deleting owner %s", self.request.id, owner_id)
                return {"status": "skipped", "reason": "account_deletion"}

    if index_only and not settings.vector_index_enabled:
        logger.warning("Index-first processing requested while vector indexing is disabled; using full pipeline")
        index_only = False

    task_id = self.request.id
    is_new_file = file_id is None
    resumed = False
    mark_bulk_processing(file_id)
    logger.info(f"[{task_id}] Starting document processing: {original_local_file}")
    log_task_progress(
        task_id,
        "process_document",
        "in_progress",
        f"Processing file: {original_local_file}",
    )

    if original_filename is None:
        original_filename = os.path.basename(original_local_file)
    if not os.path.exists(original_local_file):
        original_local_file = _original_of_earlier_attempt(self.request) or original_local_file
    if not os.path.exists(original_local_file):
        logger.error(f"[{task_id}] File {original_local_file} not found.")
        log_task_progress(
            task_id,
            "process_document",
            "failure",
            "File not found",
            detail=f"File not found on disk: {original_local_file}",
        )
        mark_bulk_terminal_failure(file_id, f"File not found on disk: {original_local_file}")
        return {"error": "File not found"}

    # 0. Check for duplicate files (if enabled)
    if settings.enable_deduplication:
        logger.info(f"[{task_id}] Computing file hash for deduplication check...")
        log_task_progress(task_id, "check_for_duplicates", "in_progress", "Computing file hash for deduplication")
        filehash = source_filehash or hash_file(original_local_file)
    else:
        logger.info(f"[{task_id}] Computing file hash (deduplication disabled)...")
        filehash = source_filehash or hash_file(original_local_file)

    file_size = os.path.getsize(original_local_file)
    mime_type, _ = mimetypes.guess_type(original_local_file)
    if not mime_type:
        mime_type = "application/octet-stream"

    logger.info(f"[{task_id}] File hash: {filehash[:10]}..., Size: {file_size} bytes, MIME: {mime_type}")

    # Log deduplication step result (only if enabled)
    if settings.enable_deduplication:
        log_task_progress(
            task_id,
            "check_for_duplicates",
            "in_progress",
            f"Hash: {filehash[:10]}..., checking for duplicates",
        )

    # Acquire DB session in the task
    # Profile OCR overrides resolved inside DB session.
    ocr_language: str | None = None
    page_edits: PageEdits | None = None
    with SessionLocal() as db:
        source_integration_id = _trusted_source_integration_id(db, task_id, owner_id, source_integration_id)
        # When file_id is provided, we are reprocessing an existing file.
        # Skip the duplicate check and reuse the existing record.
        if file_id is not None:
            existing_record = db.query(FileRecord).filter_by(id=file_id).one_or_none()
            if existing_record is None:
                logger.error(f"[{task_id}] File record with ID {file_id} not found for reprocessing.")
                log_task_progress(task_id, "process_document", "failure", "File record not found", file_id=file_id)
                return {"error": "File record not found", "file_id": file_id}
            logger.info(f"[{task_id}] Reprocessing existing file record ID: {file_id}, skipping duplicate check.")
            log_task_progress(
                task_id,
                "process_document",
                "in_progress",
                f"Reprocessing file record ID: {file_id}",
                file_id=file_id,
            )
            new_record = existing_record
            page_edits = stored_edits(new_record)
            # A normal rerun gets a fresh working copy of the proven repaired PDF.
            # Explicit OCR, index-only work and replacement inputs keep their own source.
            if not index_only and not force_cloud_ocr and original_local_file == new_record.original_file_path:
                repaired = completed_repair_source(new_record, db)
                if repaired:
                    original_local_file = repaired
                    page_edits = None  # the repaired copy was made from pages that stand as chosen already
                    mime_type = "application/pdf"
        elif (earlier := _record_of_earlier_attempt(db, self.request)) is not None:
            if earlier.is_duplicate:
                return {
                    "status": "duplicate_file",
                    "file_id": earlier.id,
                    "original_file_id": earlier.duplicate_of_id,
                    "detail": "File already processed.",
                }
            logger.info(f"[{task_id}] Continuing with file record {earlier.id} of an interrupted attempt")
            resumed = True
            new_record = earlier
            # A separator sheet can have handed the document to another person in the first attempt.
            owner_id = new_record.owner_id
        else:
            # Check for duplicate only if this is a new file (not reprocessing)
            # IMPORTANT: Only consider it a duplicate if it matches a DIFFERENT file
            existing_query = db.query(FileRecord).filter(
                FileRecord.filehash == filehash,
                FileRecord.is_duplicate.is_(False),
            )
            if settings.multi_user_enabled:
                existing_query = existing_query.filter(FileRecord.owner_id == owner_id)
            existing = existing_query.order_by(FileRecord.created_at.asc()).first()
            if existing is None:
                fallback_query = db.query(FileRecord).filter(FileRecord.filehash == filehash)
                if settings.multi_user_enabled:
                    fallback_query = fallback_query.filter(FileRecord.owner_id == owner_id)
                existing = fallback_query.order_by(FileRecord.id.asc()).first()

            # A file is only a duplicate if it matches a different file's hash
            # (not its own hash when reprocessing)
            if existing and existing.id != file_id and settings.enable_deduplication:
                logger.info(f"[{task_id}] Duplicate file detected (hash={filehash[:10]}...) Skipping processing.")
                from app.utils.tribe_inbox import document_scope

                scope = _with_parent_privacy(db, document_scope(db, owner_id, source_integration_id), split_parent_id)
                duplicate_record = FileRecord(
                    filehash=filehash,
                    original_filename=original_filename,
                    local_filename="",
                    file_size=file_size,
                    mime_type=mime_type,
                    is_duplicate=True,
                    duplicate_of_id=existing.id,
                    owner_id=owner_id,
                    source_integration_id=source_integration_id,
                    **scope,
                )
                db.add(duplicate_record)
                _remember_created_record(db, task_id, duplicate_record, "Creating record of a duplicate")
                db.commit()
                db.refresh(duplicate_record)
                _link_conversion_log(db, self.request.parent_id, duplicate_record.id)
                if index_only:
                    _set_index_first_source_state(db, task_id, "duplicate")
                    db.commit()

                if settings.enable_deduplication and settings.show_deduplication_step:
                    log_task_progress(
                        task_id,
                        "check_for_duplicates",
                        "success",
                        f"Duplicate detected - matching file ID {existing.id}",
                        file_id=duplicate_record.id,
                        detail=(
                            f"Duplicate file detected.\n"
                            f"File hash: {filehash}\n"
                            f"Original file record ID: {existing.id}\n"
                            f"This file record ID: {duplicate_record.id}\n"
                            f"Original filename: {original_filename}"
                        ),
                    )
                log_task_progress(
                    task_id,
                    "process_document",
                    "success",
                    "Duplicate file detected, skipping",
                    file_id=duplicate_record.id,
                    detail=(
                        f"Duplicate file detected.\n"
                        f"File hash: {filehash}\n"
                        f"Original file record ID: {existing.id}\n"
                        f"Original filename: {original_filename}"
                    ),
                )
                if index_only and os.path.exists(original_local_file):
                    os.remove(original_local_file)
                elif not index_only:
                    received_files.release(original_local_file, existing, sent_file)
                return {
                    "status": "duplicate_file",
                    "file_id": duplicate_record.id,
                    "original_file_id": existing.id,
                    "detail": "File already processed.",
                }

            # Not a duplicate (or deduplication disabled) -> insert a new record
            logger.info(f"[{task_id}] Creating new file record in database")
            log_task_progress(task_id, "create_file_record", "in_progress", "Creating file record")
            from app.services.document_merge import protect_new_file
            from app.utils.tribe_inbox import document_scope

            if split_parent_id is not None:
                from app.utils.active_tribe import tribe_for_part

                filing_tribe_id = tribe_for_part(db.get(FileRecord, split_parent_id), owner_id)
            scope = document_scope(db, owner_id, source_integration_id, filing_tribe_id)
            scope = _with_parent_privacy(db, scope, split_parent_id)
            new_record = FileRecord(
                filehash=filehash,
                original_filename=original_filename,
                local_filename="",  # Will fill in after we move it
                file_size=file_size,
                mime_type=mime_type,
                is_duplicate=False,
                owner_id=owner_id,
                source_integration_id=source_integration_id,
                split_parent_id=split_parent_id,
                **scope,
            )
            protect_new_file(db, new_record)
            db.add(new_record)
            _remember_created_record(db, task_id, new_record, "Creating file record")
            document_versions.add_sources(db, new_record)
            db.commit()
            db.refresh(new_record)
            _link_conversion_log(db, self.request.parent_id, new_record.id)
            if recipient_sheet_id:
                from app.utils.document_recipients import add_sheet_recipient

                add_sheet_recipient(db, new_record.id, recipient_sheet_id, owner_id)
                db.commit()
                # A sheet can hand a Tribe inbox document to a person: follow the new owner.
                owner_id = new_record.owner_id
            if addressee_ids:
                from app.utils.pass_on import address_to

                address_to(db, new_record, addressee_ids)
                db.commit()
            logger.info(f"[{task_id}] File record created with ID: {new_record.id}")
            log_task_progress(
                task_id,
                "create_file_record",
                "success",
                f"File record ID: {new_record.id}",
                file_id=new_record.id,
            )
            # Update the check_for_duplicates step now that file_id is available.
            # This must happen after initialize_file_steps() which creates the
            # step as "pending".  The dedup check already passed at this point.
            if settings.enable_deduplication:
                log_task_progress(
                    task_id,
                    "check_for_duplicates",
                    "success",
                    "New file - no duplicates found",
                    file_id=new_record.id,
                )

        # 1. Generate a UUID-based filename for storage
        file_ext = os.path.splitext(original_local_file)[1]
        file_uuid = str(uuid.uuid4())
        new_filename = f"{file_uuid}{file_ext}"

        # 2. Save immutable copy to /workdir/original (only for new files, not reprocessing)
        # For reprocessing, the original_file_path should already exist in the database
        staged_sent_file = None
        original_saved = bool(
            resumed and new_record.original_file_path and os.path.exists(new_record.original_file_path)
        )
        if file_id is None and not original_saved:  # New file - save original copy
            # This copy serves as the permanent, untouched reference of the ingested file
            original_dir = os.path.join(settings.workdir, "original")
            os.makedirs(original_dir, exist_ok=True)

            # Use collision-resistant naming with -0001, -0002 suffixes
            base_name = os.path.splitext(new_filename)[0]
            original_file_path = get_unique_filepath_with_counter(original_dir, base_name, file_ext)

            logger.info(f"[{task_id}] Saving immutable original to: {original_file_path}")
            log_task_progress(
                task_id,
                "save_original",
                "in_progress",
                f"Saving original to {os.path.basename(original_file_path)}",
                file_id=new_record.id,
            )
            shutil.copy(original_local_file, original_file_path)
            log_task_progress(
                task_id,
                "save_original",
                "success",
                f"Original saved: {os.path.basename(original_file_path)}",
                file_id=new_record.id,
            )

            # Update the DB with original_file_path
            new_record.original_file_path = original_file_path
            if sent_file:
                staged_sent_file = sent_files.keep(new_record, sent_file, original_file_path, source_filehash)
        elif archived := _archive_missing_original(new_record, original_local_file):
            logger.info(f"[{task_id}] Reprocessing: stored the missing original at {archived}")
            new_record.original_file_path = archived
            log_task_progress(
                task_id,
                "save_original",
                "success",
                f"Original saved: {os.path.basename(archived)}",
                file_id=new_record.id,
            )
        elif not new_record.original_file_path:
            logger.warning(f"[{task_id}] Reprocessing: no original stored and the input is not the original")
            log_task_progress(
                task_id,
                "save_original",
                "skipped",
                "Reprocessing: the input is not the original file, nothing stored",
                file_id=new_record.id,
            )
        else:
            # Reprocessing - original should already exist
            logger.info(f"[{task_id}] Reprocessing: original file already saved at {new_record.original_file_path}")
            log_task_progress(
                task_id,
                "save_original",
                "success",
                "Reprocessing: using existing original",
                file_id=new_record.id,
            )

        document_versions.keep_received(db, new_record)
        # The progress log below writes in a session of its own, which on SQLite would wait for this one.
        db.commit()
        if staged_sent_file is not None:
            staged_sent_file.unlink(missing_ok=True)  # kept beside the original now

        # 3. Copy to /workdir/tmp for processing
        tmp_dir = os.path.join(settings.workdir, "tmp")
        os.makedirs(tmp_dir, exist_ok=True)
        # A sender's Content-Type or filename is only a fallback for opaque
        # staging paths. Some hosts lack a MIME mapping even for supported DOCX files.
        is_pdf = mime_type == "application/pdf" or file_ext.lower() == ".pdf"
        if mime_type == "application/octet-stream" and file_ext.lower() not in ALLOWED_EXTENSIONS:
            is_pdf = (
                new_record.mime_type == "application/pdf"
                or original_filename.lower().endswith(".pdf")
                or (new_record.original_filename or "").lower().endswith(".pdf")
                or _starts_like_pdf(original_local_file)
            )
        if is_pdf and file_ext.lower() != ".pdf":
            new_filename = f"{file_uuid}.pdf"
        new_local_path = os.path.join(tmp_dir, new_filename)

        logger.info(f"[{task_id}] Copying file to processing area: {new_local_path}")
        log_task_progress(
            task_id,
            "copy_file",
            "in_progress",
            f"Copying file to {new_filename}",
            file_id=new_record.id,
        )
        # Copy the file instead of moving it
        shutil.copy(original_local_file, new_local_path)
        pdf_kind = None
        decoded = False
        needs_conversion = False
        if is_pdf:
            with open(new_local_path, "rb") as source:
                pdf_kind = mislabelled_pdf_kind(source)
            if pdf_kind == "base64_pdf":
                decoded = decode_base64_pdf(new_local_path)
            elif pdf_kind == "einvoice_xml":
                # Only the working copy and the converter's input name change.
                # The converter returns a real PDF under the same file_id.
                new_filename = f"{file_uuid}.xml"
                xml_path = os.path.join(tmp_dir, new_filename)
                os.replace(new_local_path, xml_path)
                new_local_path = xml_path
                stem = os.path.splitext(new_record.original_filename or original_filename)[0]
                original_filename = sanitize_filename(stem) + ".xml"
                is_pdf = False
                needs_conversion = True
            else:
                content_type = detect_content_type(new_local_path) or UNKNOWN
                if content_type != PDF:
                    new_record.mime_type = content_type  # shown on the page instead of the type the name claims
                # Once a person had it converted, reading it again must not stop at the wrong name.
                requested = convert_content or bool(new_record.processed_file_path)
                if extension := conversion_extension(content_type, requested=requested):
                    # Only the working copy gets its true name. The converter returns a PDF under the same file_id.
                    new_filename = f"{file_uuid}{extension}"
                    converted_path = os.path.join(tmp_dir, new_filename)
                    os.replace(new_local_path, converted_path)
                    new_local_path = converted_path
                    stem = os.path.splitext(new_record.original_filename or original_filename)[0]
                    original_filename = sanitize_filename(stem) + extension
                    is_pdf = False
                    needs_conversion = True
                    pdf_kind = None
        elif (new_record.mime_type or UNKNOWN) == UNKNOWN:
            new_record.mime_type = detect_content_type(new_local_path) or UNKNOWN
        log_task_progress(
            task_id,
            "copy_file",
            "success",
            f"File copied to {new_filename}",
            file_id=new_record.id,
        )

        # Update the DB with local_filename
        new_record.local_filename = new_local_path
        _apply_pre_processing_routing(db, new_record, owner_id, task_id)
        snapshot_workflow_plan(db, new_record)
        initialize_file_steps(db, new_record.id, workflow_stages=workflow_stage_keys(new_record))
        if is_pdf:
            close_old_conversion_failure(db, new_record.id)
        db.commit()
        if is_new_file and not index_only:
            received_files.release(original_local_file, new_record)

        if new_record.pipeline_assignment_source == "routing_rule":
            log_task_progress(
                task_id,
                "route_pipeline",
                "success",
                "Processing profile selected by routing rule",
                file_id=new_record.id,
                detail=new_record.pipeline_assignment_reason,
            )
            if getattr(new_record, "delivery_suppressed", False) is not True:
                _dispatch_routed_webhook(new_record, task_id)
        elif new_record.pipeline_assignment_source == "default":
            log_task_progress(
                task_id,
                "route_pipeline",
                "skipped",
                "No routing rule matched; using default profile",
                file_id=new_record.id,
                detail=new_record.pipeline_assignment_reason,
            )

        # Look up processing-profile OCR overrides before the session closes.
        # This reads the OCR step config from the file's assigned pipeline (or
        # the user/system default pipeline) so the settings are available when
        # dispatching process_with_ocr below.
        ocr_config = _get_pipeline_ocr_config(db, new_record, owner_id)
        ocr_language = ocr_config["ocr_language"] if isinstance(ocr_config["ocr_language"], str) else None
        force_cloud_ocr = force_cloud_ocr or bool(ocr_config["force_cloud_ocr"])
        if ocr_language:
            logger.info(f"[{task_id}] Processing profile OCR language configured: {ocr_language!r}")
        if force_cloud_ocr:
            logger.info(f"[{task_id}] Processing profile forced OCR processing enabled")

        # Store file_id before session closes to avoid DetachedInstanceError
        file_id = new_record.id
        document_owner = new_record.owner_id

    # Record the outcome after the working path and processing steps are committed,
    # before page counting, OCR or recovery tools can find a nested PDF.
    if pdf_kind == "zip":
        return _mark_invalid_pdf(task_id, file_id, error_code=ZIP_PDF_ERROR_CODE, message=ZIP_PDF_MESSAGE)
    if pdf_kind == "other_xml":
        return _mark_invalid_pdf(task_id, file_id, error_code=XML_PDF_ERROR_CODE, message=XML_PDF_MESSAGE)
    if pdf_kind == "base64_pdf":
        if not decoded:
            return _mark_invalid_pdf(task_id, file_id, diagnostic="base64_encoded_pdf")
        log_task_progress(
            task_id,
            "repair_pdf",
            "success",
            translate("pdf.repaired_base64"),
            file_id=file_id,
            detail="repaired_base64",
        )

    if is_pdf:  # everything else comes back here as a PDF
        if _opens_without_pages(new_local_path) and not _try_repair_pdf(task_id, file_id, new_local_path):
            return _stop_unreadable_pdf(task_id, file_id, new_local_path, None)
        book_document(file_id, count_pages(new_local_path))
        if page_edits is not None:
            # Text a scanner read from pages lying on their side is of no use.
            if page_edits.only_turned or any(page.turn or page.mirror for page in page_edits.pages):
                force_cloud_ocr = force_cloud_ocr or detect_pdf_text_source(new_local_path) == TextSource.OCR_PREVIOUS
            force_cloud_ocr = _edit_pages(task_id, file_id, new_local_path, page_edits) or force_cloud_ocr

    quality = quality_kwargs(self, quality_level)

    def queue_ocr(original_text: str | None = None) -> None:
        """Only new arrivals and explicit reprocessing pass through scan clean-up."""
        # Unclaimed files in a multi-user quarantine have no editor yet.
        editable = document_owner is not None or not settings.multi_user_enabled
        if is_pdf and not index_only and editable and settings.scan_cleanup_enabled is True:
            clean_scan_pages.delay(
                new_filename, file_id, original_text, language=ocr_language, owner_id=document_owner, **quality
            )
        elif original_text is None:
            process_with_ocr.delay(new_filename, file_id, language=ocr_language, **quality)
        else:
            process_with_ocr.delay(new_filename, file_id, original_text, language=ocr_language, **quality)

    if (
        is_pdf
        and ((is_new_file and not resumed) or ((resumed or fresh_intake) and not _split_check_started(file_id)))
        and not index_only
        and not split_checked
        and split_parent_id is None
        and getattr(settings, "split_on_ingest_enabled", False)
        and _pdf_page_count(new_local_path) >= 2
        and not is_signed(new_local_path)  # its parts would lose the signature
    ):
        from app.tasks.split_on_ingest import split_incoming_document

        log_task_progress(
            task_id,
            "process_document",
            "success",
            "Queued for the check for several documents",
            file_id=file_id,
        )
        split_incoming_document.delay(file_id, owner_id=owner_id, source_integration_id=source_integration_id)
        return {"file": new_local_path, "status": "Queued for split check", "file_id": file_id}

    # 2. Check for embedded text (outside the DB session to avoid long open transactions)
    # Skip local text extraction if force_cloud_ocr is True
    if force_cloud_ocr and not needs_conversion:
        if is_pdf:
            try:
                _read_document_pdf(new_local_path, document_owner, "validate")
            except (EncryptedPdfPasswordRequiredError, FileNotDecryptedError) as error:
                logger.info("[%s] Stopped forced OCR for a password-protected PDF", task_id)
                return _mark_encrypted_pdf_password_required(task_id, file_id, error)
            except PdfReadError as exc:
                if not _try_repair_pdf(task_id, file_id, new_local_path):
                    logger.warning("[%s] Stopped forced OCR for an invalid PDF (%s)", task_id, type(exc).__name__)
                    return _stop_unreadable_pdf(task_id, file_id, new_local_path, getattr(exc, "reason", None))
            except DeprecationError as exc:
                # pypdf 7 refuses abbreviated filter names such as /Fl that older
                # PDF writers used. Poppler renders those files fine, so OCR goes on.
                logger.warning("[%s] pypdf cannot read this PDF, continuing with OCR: %s", task_id, exc)
            except LimitReachedError as exc:
                logger.warning("[%s] Stopped forced OCR at the PDF parser safety limit: %s", task_id, exc)
                return _mark_invalid_pdf(
                    task_id,
                    file_id,
                    diagnostic="pdf_parser_limit",
                    error_code=PDF_PARSER_LIMIT_ERROR_CODE,
                    message=PDF_PARSER_LIMIT_MESSAGE,
                )
        if index_only:
            return _mark_index_first_pending(
                task_id,
                file_id,
                "Force OCR is required",
                original_input_path=original_local_file,
                working_path=new_local_path,
            )
        logger.info(f"[{task_id}] Force Cloud OCR requested, skipping embedded text check")
        log_task_progress(
            task_id,
            "check_text",
            "success",
            "Force Cloud OCR requested, queuing OCR",
            file_id=file_id,
        )
        # Mark local text extraction as skipped since force_cloud_ocr was requested
        log_task_progress(
            task_id,
            "extract_text",
            "skipped",
            "Force cloud OCR requested, skipping local extraction",
            file_id=file_id,
        )
        log_task_progress(
            task_id,
            "process_document",
            "success",
            "Queued for forced OCR processing",
            file_id=file_id,
        )
        queue_ocr()
        return {"file": new_local_path, "status": "Queued for forced OCR", "file_id": file_id}

    # If the file is not a PDF, skip embedded text check and convert to PDF first
    if not is_pdf:
        if index_only:
            return _mark_index_first_pending(
                task_id,
                file_id,
                "PDF conversion is required",
                original_input_path=original_local_file,
                working_path=new_local_path,
            )
        logger.info(f"[{task_id}] Non-PDF file detected, queuing PDF conversion before OCR")
        log_task_progress(
            task_id,
            "check_text",
            "skipped",
            "Non-PDF file detected, converting to PDF",
            file_id=file_id,
        )
        # Mark local text extraction as skipped since the file needs PDF conversion first
        log_task_progress(
            task_id,
            "extract_text",
            "skipped",
            "Non-PDF file, text extraction deferred to OCR after conversion",
            file_id=file_id,
        )
        log_task_progress(
            task_id,
            "process_document",
            "success",
            "Queued for PDF conversion",
            file_id=file_id,
        )
        conversion_options = {"force_cloud_ocr": True} if force_cloud_ocr else {}
        celery.send_task(
            "app.tasks.convert_to_pdf.convert_to_pdf",
            args=[new_local_path, original_filename],
            kwargs={
                "owner_id": document_owner if not is_new_file else owner_id,
                "file_id": file_id,
                **quality,
                **conversion_options,
            },
        )
        return {"file": new_local_path, "status": "Queued for PDF conversion", "file_id": file_id}

    logger.info(f"[{task_id}] Checking for embedded text in PDF")
    log_task_progress(
        task_id,
        "check_text",
        "in_progress",
        "Checking for embedded text",
        file_id=file_id,
    )
    poppler_text: str | None = None
    text_fallback_detail: str | None = None
    repair_attempted = False
    while True:
        try:
            has_text = bool(_read_document_pdf(new_local_path, document_owner, "check"))
        except (EncryptedPdfPasswordRequiredError, FileNotDecryptedError) as error:
            logger.info("[%s] Stopped processing a password-protected PDF", task_id)
            return _mark_encrypted_pdf_password_required(task_id, file_id, error)
        except PdfReadError as exc:
            strict_text = _extract_text_with_strict_pdf_fallback(new_local_path)
            if strict_text is None:
                if not repair_attempted:
                    # One repair pass, then read the repaired copy again.
                    repair_attempted = True
                    if _try_repair_pdf(task_id, file_id, new_local_path):
                        continue
                damaged_text = _extract_text_from_damaged_pages(new_local_path)
                if damaged_text is None:
                    logger.warning("[%s] Stopped processing an invalid PDF (%s)", task_id, type(exc).__name__)
                    return _stop_unreadable_pdf(task_id, file_id, new_local_path, getattr(exc, "reason", None))
                poppler_text = damaged_text
                text_fallback_detail = "poppler_after_damaged_page"
            else:
                poppler_text = strict_text
                text_fallback_detail = "strict_poppler_after_pdf_parser_error"
            has_text = bool(poppler_text.strip())
        except DeprecationError as exc:
            # pypdf 7 refuses abbreviated filter names (/Fl, /AHx, ...) outside
            # inline images; Poppler still reads these older PDFs.
            logger.warning("[%s] Falling back to local Poppler for a PDF pypdf cannot decode: %s", task_id, exc)
            poppler_text = _extract_text_with_poppler(new_local_path)
            has_text = bool(poppler_text and poppler_text.strip())
            text_fallback_detail = "poppler_after_pypdf_unsupported_filter"
        except LimitReachedError as exc:
            logger.warning("[%s] Falling back to local Poppler after the PDF parser safety limit: %s", task_id, exc)
            poppler_text = _extract_text_with_poppler(new_local_path)
            if poppler_text is None:
                return _mark_invalid_pdf(
                    task_id,
                    file_id,
                    diagnostic="pdf_parser_limit",
                    error_code=PDF_PARSER_LIMIT_ERROR_CODE,
                    message=PDF_PARSER_LIMIT_MESSAGE,
                )
            has_text = True
            text_fallback_detail = "poppler_after_pdf_parser_limit"
        break

    if has_text:
        logger.info(f"[{task_id}] PDF {original_local_file} contains embedded text. Processing locally.")
        log_task_progress(
            task_id,
            "check_text",
            "success",
            "Embedded text found, extracting locally",
            file_id=file_id,
        )

        # Extract text locally
        logger.info(f"[{task_id}] Extracting text from PDF")
        log_task_progress(
            task_id,
            "extract_text",
            "in_progress",
            "Extracting text locally",
            file_id=file_id,
        )
        extracted_text = poppler_text or ""
        if poppler_text is None:
            try:
                extracted_text = _read_document_pdf(new_local_path, document_owner, "extract")
            except (EncryptedPdfPasswordRequiredError, FileNotDecryptedError) as error:
                logger.info("[%s] Stopped processing a password-protected PDF", task_id)
                return _mark_encrypted_pdf_password_required(task_id, file_id, error)
            except PdfReadError as exc:
                strict_text = _extract_text_with_strict_pdf_fallback(new_local_path)
                text_fallback_detail = "strict_poppler_after_pdf_parser_error"
                if strict_text is None:
                    strict_text = _extract_text_from_damaged_pages(new_local_path) or None
                    text_fallback_detail = "poppler_after_damaged_page"
                if strict_text is None:
                    logger.warning("[%s] Stopped extracting text from an invalid PDF (%s)", task_id, type(exc).__name__)
                    return _mark_invalid_pdf(
                        task_id, file_id, failed_step="extract_text", diagnostic=getattr(exc, "reason", None)
                    )
                poppler_text = strict_text
                extracted_text = strict_text
            except DeprecationError as exc:
                logger.warning("[%s] Falling back to local Poppler for a PDF pypdf cannot decode: %s", task_id, exc)
                poppler_text = _extract_text_with_poppler(new_local_path) or ""
                extracted_text = poppler_text
                text_fallback_detail = "poppler_after_pypdf_unsupported_filter"
            except LimitReachedError as exc:
                logger.warning("[%s] Falling back to local Poppler at the PDF parser safety limit: %s", task_id, exc)
                poppler_text = _extract_text_with_poppler(new_local_path)
                if poppler_text is None:
                    return _mark_invalid_pdf(
                        task_id,
                        file_id,
                        failed_step="extract_text",
                        diagnostic="pdf_parser_limit",
                        error_code=PDF_PARSER_LIMIT_ERROR_CODE,
                        message=PDF_PARSER_LIMIT_MESSAGE,
                    )
                extracted_text = poppler_text
                text_fallback_detail = "poppler_after_pdf_parser_limit"

        logger.info(f"[{task_id}] Extracted {len(extracted_text)} characters")
        log_task_progress(
            task_id,
            "extract_text",
            "success",
            f"Extracted {len(extracted_text)} characters",
            file_id=file_id,
            detail=text_fallback_detail,
        )

        if index_only:
            return _complete_index_first_document(
                task_id=task_id,
                file_id=file_id,
                extracted_text=extracted_text,
                original_filename=original_filename,
                original_input_path=original_local_file,
                working_path=new_local_path,
            )

        # ----------------------------------------------------------------
        # AI-based text quality check
        # Digitally-created PDFs are always trusted; OCR-sourced or unknown
        # PDFs are validated.  Poor-quality text triggers automatic re-OCR.
        # ----------------------------------------------------------------
        if settings.enable_text_quality_check:
            text_source = detect_pdf_text_source(new_local_path)
            logger.info(f"[{task_id}] Detected PDF text source: {text_source.value}")

            quality_result = check_text_quality(extracted_text, text_source)
            logger.info(
                f"[{task_id}] Text quality check result: "
                f"good={quality_result.is_good_quality}, score={quality_result.quality_score}, "
                f"source={quality_result.text_source.value}, feedback={quality_result.feedback!r}"
            )

            # Persist the quality score immediately so it's available for filtering
            # even if the file is later sent to OCR for re-processing.
            with SessionLocal() as _db:
                _rec = _db.query(FileRecord).filter_by(id=file_id).first()
                if _rec:
                    _rec.ocr_quality_score = quality_result.quality_score
                    _db.commit()

            if not quality_result.is_good_quality:
                # Poor quality: discard embedded text and re-OCR instead.
                # Pass the original embedded text so the OCR task can compare
                # its result against the original and keep the better version.
                issues_str = ", ".join(quality_result.issues) if quality_result.issues else "unspecified"
                detail_msg = (
                    f"Text quality check FAILED – score={quality_result.quality_score}/100, "
                    f"source={quality_result.text_source.value}, issues=[{issues_str}].\n"
                    f"AI feedback: {quality_result.feedback}\n"
                    f"Embedded text will be compared with fresh OCR output; best version will be used."
                )
                logger.warning(f"[{task_id}] {detail_msg}")
                log_task_progress(
                    task_id,
                    "check_text_quality",
                    "warning",
                    f"Poor embedded text detected (score={quality_result.quality_score}/100); queued OCR comparison",
                    file_id=file_id,
                    detail=detail_msg,
                )
                log_task_progress(
                    task_id,
                    "process_document",
                    "success",
                    "Queued for OCR (text quality too low)",
                    file_id=file_id,
                )
                queue_ocr(extracted_text)
                return {
                    "file": new_local_path,
                    "status": "Queued for OCR (poor embedded text quality)",
                    "file_id": file_id,
                }

            # Good quality: record the result and proceed with local extraction.
            detail_msg = (
                f"Text quality check PASSED – score={quality_result.quality_score}/100, "
                f"source={quality_result.text_source.value}.\n"
                f"AI feedback: {quality_result.feedback}"
            )
            log_task_progress(
                task_id,
                "check_text_quality",
                "success",
                f"Text quality OK (score={quality_result.quality_score}/100)",
                file_id=file_id,
                detail=detail_msg,
            )

        # Mark OCR as skipped since we extracted text locally
        log_task_progress(
            task_id,
            "process_with_ocr",
            "skipped",
            "Local text extraction succeeded, OCR not needed",
            file_id=file_id,
        )

        # Call metadata extraction directly
        logger.info(f"[{task_id}] Queueing metadata extraction")
        log_task_progress(
            task_id,
            "process_document",
            "success",
            "Queued for metadata extraction",
            file_id=file_id,
        )
        extract_metadata_with_gpt.delay(new_filename, extracted_text, file_id, **quality)
        return {
            "file": new_local_path,
            "status": "Text extracted locally",
            "file_id": file_id,
        }

    # 3. If no embedded text, queue OCR processing
    if index_only:
        return _mark_index_first_pending(
            task_id,
            file_id,
            "No usable embedded text",
            original_input_path=original_local_file,
            working_path=new_local_path,
            embedded_text_checked=True,
        )
    logger.info(f"[{task_id}] No embedded text found. Queueing OCR processing")
    log_task_progress(
        task_id,
        "check_text",
        "success",
        "No embedded text, queuing OCR",
        file_id=file_id,
    )

    # Mark local text extraction as skipped since we're using cloud OCR
    log_task_progress(
        task_id,
        "extract_text",
        "skipped",
        "No embedded text, using OCR instead",
        file_id=file_id,
    )

    log_task_progress(
        task_id,
        "process_document",
        "success",
        "Queued for OCR processing",
        file_id=file_id,
    )
    queue_ocr()
    return {"file": new_local_path, "status": "Queued for OCR", "file_id": file_id}
