#!/usr/bin/env python3

import json
import logging
import os
import re
import shutil
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pypdf
from sqlalchemy.exc import SQLAlchemyError

# Import the shared Celery instance
from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FILE_SHARE_ROLE_EDITOR, FileRecord
from app.tasks.finalize_document_storage import finalize_document_storage
from app.tasks.retry_config import BaseTaskWithRetry
from app.utils import (
    archive_pdf,
    arrival_stamp,
    document_versions,
    get_unique_filepath_with_counter,
    log_task_progress,
    remove_nul_bytes,
)
from app.utils.ai_consent import current_ai_owner
from app.utils.file_metadata import document_title, preserve_edits, stored_metadata
from app.utils.filename_utils import sanitize_filename
from app.utils.page_turns import stored_turns
from app.utils.signed_pdf import add_page, is_signed, signed_file
from app.utils.text_repair import (
    _source_version,
    bind_repaired_output,
    public_metadata,
    retain_repair_history,
)
from app.utils.times import as_utc
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)

# Directory constants - defined here to avoid hardcoded strings (BAN-B108)
# Note: These are application-specific subdirectories within settings.workdir,
# not system temporary directories. The workdir is a configurable path specific
# to this application. For actual temporary file creation, tempfile module is
# used (see line 70: tempfile.NamedTemporaryFile)
TMP_SUBDIR = "tmp"
PROCESSED_SUBDIR = "processed"
#: Seconds a new document waits for its turn at the time stamping service.
ARCHIVE_STAMP_WAIT = 30


def _dispatch_metadata_updated_webhook(file_record: FileRecord, metadata: dict, task_id: str | None) -> None:
    """Dispatch metadata updates without making document processing depend on webhooks."""
    if not metadata:
        return
    try:
        from app.utils.webhook import dispatch_webhook_event

        dispatch_webhook_event(
            "document.metadata_updated",
            {
                "file_id": file_record.id,
                "filename": file_record.original_filename,
                "updated_fields": sorted(metadata.keys()),
                "owner_id": file_record.owner_id,
            },
        )
    except Exception as webhook_exc:
        logger.warning(
            "[%s] Failed to dispatch document.metadata_updated webhook: %s",
            task_id,
            webhook_exc,
        )


def persist_metadata(metadata, final_pdf_path, original_file_path=None, processed_file_path=None):
    """
    Saves the metadata dictionary to a JSON file with the same base name as the final PDF.
    For example, if final_pdf_path is "<workdir>/processed/MyFile.pdf",
    the metadata will be saved as "<workdir>/processed/MyFile.json".

    Optionally augments the metadata with file path references for traceability.

    Args:
        metadata: Dictionary of metadata to save
        final_pdf_path: Path to the final PDF file
        original_file_path: Optional path to the immutable original file
        processed_file_path: Optional path to the processed file

    Returns:
        str: Path to the created JSON file
    """
    base, _ = os.path.splitext(final_pdf_path)
    json_path = base + ".json"

    # Augment metadata with file path references if provided
    metadata_with_paths = public_metadata(metadata)
    if original_file_path:
        metadata_with_paths["original_file_path"] = original_file_path
    if processed_file_path:
        metadata_with_paths["processed_file_path"] = processed_file_path

    # Write to a unique temp file in the same directory and swap it in, so a
    # reader (or a concurrent writer) never sees a half-written or interleaved
    # sidecar such as "Extra data: line 22 column 2".
    fd, tmp_json_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(base)}.", suffix=".json.tmp", dir=os.path.dirname(json_path) or None
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(metadata_with_paths, f, ensure_ascii=False, indent=2)
        os.replace(tmp_json_path, json_path)
    except BaseException:
        try:
            os.remove(tmp_json_path)
        except OSError:
            pass
        raise
    return json_path


def _claim_processed_path(final_dir: str, suggested_filename: str, task_id: str | None) -> str:
    """Pick a free ``processed/`` path and create it exclusively.

    Several workers can finish documents with the same suggested filename at
    the same moment. ``get_unique_filepath_with_counter`` only checks for
    existence, so without a claim two documents would be moved onto the same
    path and overwrite each other's PDF and JSON sidecar.
    """
    candidate = get_unique_filepath_with_counter(final_dir, suggested_filename, extension=".pdf")
    for _ in range(50):
        try:
            os.close(os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            return candidate
        except FileExistsError:
            candidate = get_unique_filepath_with_counter(final_dir, suggested_filename, extension=".pdf")
        except OSError as exc:
            logger.warning("[%s] Could not reserve %s (%s); using it unreserved", task_id, candidate, exc)
            return candidate
    return candidate


def _put_in_place(finished: str, final_path: str, file_id: int | None) -> None:
    """Move the finished PDF to *final_path*, after the file it may replace has its version (#2082).

    The working copy can lie on another disk, where a move writes into the existing file. A kept version is a hard
    link to that file, so the PDF is brought next to its place first and swapped in.
    """
    if file_id:
        with SessionLocal() as db:
            record = db.query(FileRecord).filter_by(id=file_id).first()
            if record is not None:
                document_versions.keep_present(db, record, turned=False)
                db.commit()
    with tempfile.TemporaryDirectory(dir=os.path.dirname(final_path), prefix=".publish-") as folder:
        staged = os.path.join(folder, os.path.basename(final_path))
        shutil.move(finished, staged)
        os.replace(staged, final_path)


def _own_processed_path(final_dir: str, suggested_filename: str, file_id: int | None) -> str | None:
    """Return the present processed path of a document with turned pages when its name stays the same.

    The turned version then replaces the old one, here and in every storage that keeps one file per name. With a new
    counter in the name both would lie next to each other.
    """
    if file_id is None:
        return None
    with SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id).first()
        if stored_turns(record) is None or not record.processed_file_path:
            return None
        directory, name = os.path.split(record.processed_file_path)
        if os.path.realpath(directory) != os.path.realpath(final_dir) or not os.path.isfile(record.processed_file_path):
            return None
        if not re.fullmatch(re.escape(suggested_filename) + r"(-\d{4})?\.pdf", name):
            return None
        shared = db.query(FileRecord.id).filter(
            FileRecord.processed_file_path == record.processed_file_path, FileRecord.id != file_id
        )
        return None if shared.first() else os.path.join(final_dir, name)


def _recover_missing_source(missing_path: str, file_id: int | None, task_id: str) -> str | None:
    """Find a usable source PDF when the intermediate file handed to this task is gone.

    Intermediate pipeline files in ``workdir/tmp`` can disappear while a task waits in
    a long queue (for example through the temp-file cleanup job). The metadata has
    already been extracted at that point, so embedding it into the document's working
    copy (``FileRecord.local_filename``) or a fresh tmp copy of the saved original is
    better than failing the whole document.

    Args:
        missing_path: The path this task was given, which no longer exists.
        file_id: The ``FileRecord`` id, if known.
        task_id: Celery task id, used for logging.

    Returns:
        A path inside ``workdir/tmp`` that exists, or ``None`` if nothing was found.
    """
    if file_id is None:
        return None
    try:
        with SessionLocal() as db:
            record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
            if record is None:
                return None
            working_copy = record.local_filename
            original = record.original_file_path
    except SQLAlchemyError as exc:
        logger.error(f"[{task_id}] Could not look up file_id {file_id} to recover its source: {exc}")
        return None

    tmp_dir = Path(settings.workdir) / TMP_SUBDIR
    try:
        tmp_resolved = tmp_dir.resolve()
        if working_copy and working_copy != missing_path:
            candidate = Path(working_copy).resolve()
            if candidate.is_relative_to(tmp_resolved) and candidate.is_file():
                logger.warning(f"[{task_id}] Intermediate file missing; using working copy {candidate.name}")
                return str(candidate)

        if original and os.path.isfile(original):
            # Copy into tmp under the missing file's (sanitized) name, so the original
            # itself is never modified or deleted by the post-embed cleanup.
            target_name = sanitize_filename(os.path.basename(missing_path)) or f"recovered_{file_id}.pdf"
            target = tmp_dir / target_name
            tmp_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy(original, target)
            logger.warning(f"[{task_id}] Intermediate file missing; restored {target.name} from the saved original")
            return str(target)
    except (OSError, ValueError) as exc:
        logger.error(f"[{task_id}] Could not recover a source file for file_id {file_id}: {exc}")
    return None


def _signed_source(file_id: int | None) -> str | None:
    """Return the signed PDF of a document. It is used byte for byte instead of the working copy of the pipeline."""
    if not file_id:
        return None
    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        return signed_file(record) if record is not None else None


def _make_archive_copy(path: str, file_id: int | None, task_id: str | None) -> None:
    """Turn the copy that gets filed into PDF/A with a time stamp. When that fails, it is filed as it is."""
    with SessionLocal() as db:
        arrived = db.query(FileRecord.created_at).filter(FileRecord.id == file_id).scalar() if file_id else None
    # A new document waits for its turn at the service. Old ones that are processed again in bulk must not queue up.
    recent = arrived is not None and as_utc(arrived) > datetime.now(UTC) - arrival_stamp.LOOKBACK
    log_task_progress(task_id, "archive_pdf", "in_progress", "Making a PDF/A copy", file_id=file_id)
    done, note = archive_pdf.archive_in_place(Path(path), wait=ARCHIVE_STAMP_WAIT if recent else 0)
    log_task_progress(task_id, "archive_pdf", "success" if done else "skipped", note, file_id=file_id)


def _write_pdf_metadata(source_path: str, target_path: str, metadata: dict) -> None:
    """Write a copy of *source_path* with the document metadata to *target_path*. A signed PDF is copied as it is.

    The source is only read and the target only written, so a failure can never
    leave a half-written source behind.
    """
    if is_signed(source_path):
        shutil.copy(source_path, target_path)
        return
    with open(source_path, "rb") as source:
        pdf_reader = pypdf.PdfReader(source)
        pdf_writer = pypdf.PdfWriter()
        for page in pdf_reader.pages:
            add_page(pdf_writer, page)
        pdf_writer.add_metadata(
            {
                "/Title": str(metadata.get("filename") or "Unknown Document"),
                "/Author": str(metadata.get("absender") or "Unknown"),
                "/Subject": str(metadata.get("document_type") or "Unknown"),
                "/Keywords": ", ".join(str(tag) for tag in (metadata.get("tags") or [])),
            }
        )
        with open(target_path, "wb") as target:
            pdf_writer.write(target)


def _remove_quietly(path: str, task_id: str | None) -> None:
    """Delete a temporary file if it exists, logging instead of raising."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.warning("[%s] Could not remove temporary file %s: %s", task_id, path, exc)


def _remove_superseded_input(source: Path, repaired: Path, repair: dict, task_id: str | None) -> None:
    """Discard only the exact temporary intake replaced by this successfully embedded repair."""
    tmp = Path(settings.workdir) / TMP_SUBDIR
    try:
        if tmp.is_symlink() or source.is_symlink() or repaired.is_symlink():
            return
        if source.parent.resolve() != tmp.resolve() or repaired.parent.resolve() != tmp.resolve():
            return
        if repair.get("source") == _source_version(source) and repair.get("working_copy") == _source_version(repaired):
            source.unlink()
    except OSError:
        logger.warning("[%s] Could not clean up superseded scan input", task_id)


def _name_from_upload(name: str, file_id: int | None) -> str:
    """Return the name the document arrived with when *name* is only the UUID of the working copy.

    Without AI nobody suggests a name, and a destination full of UUIDs is useless to people.
    """
    try:
        uuid.UUID(os.path.splitext(name)[0])
    except ValueError:
        return name
    if not file_id:
        return name
    with SessionLocal() as db:
        original = db.query(FileRecord.original_filename).filter(FileRecord.id == file_id).scalar()
    return original if isinstance(original, str) and os.path.splitext(original)[0].strip() else name


@celery.task(base=BaseTaskWithRetry, bind=True)
def embed_metadata_into_pdf(
    self,
    local_file_path: str,
    extracted_text: str,
    metadata: dict,
    file_id: int | None = None,
    *,
    refile: bool = False,
    fallback_name: str | None = None,
):
    """
    Embeds extracted metadata into the PDF's standard metadata fields.
    The mapping is as follows:
      - title: uses the extracted metadata "filename"
      - author: uses "absender" (or "Unknown" if missing)
      - subject: uses "document_type" (or "Unknown")
      - keywords: a comma‐separated list from the "tags" field

    After processing, the file is moved to
      <workdir>/processed/<suggested_filename.pdf>
    where <suggested_filename.pdf> is derived from metadata["filename"].
    Additionally, the metadata is persisted to a JSON file with the same base name.
    """
    task_id = self.request.id
    # Retry payloads can contain raw PDF text, so sanitize at this durable
    # persistence boundary before PostgreSQL, search indexing, or translation.
    metadata = public_metadata(metadata or {})
    extracted_text = remove_nul_bytes(extracted_text)
    logger.info(f"[{task_id}] Starting metadata embedding for: {local_file_path}")
    log_task_progress(
        task_id,
        "embed_metadata_into_pdf",
        "in_progress",
        f"Embedding metadata into {os.path.basename(local_file_path)}",
        file_id=file_id,
    )

    # Get file_id from database if not provided (fallback only, prefer passing file_id explicitly)
    if file_id is None:
        with SessionLocal() as db:
            file_record = db.query(FileRecord).filter_by(local_filename=local_file_path).first()
            if file_record:
                file_id = file_record.id

    # Check for file existence; if not found, try the known shared tmp directory,
    # then fall back to the document's own working copy or its saved original.
    if refile and (not file_id or not os.path.isfile(local_file_path)):
        # A refile is bound to this exact record and source. No basename fallback.
        raise FileNotFoundError("Refile source unavailable")
    if not os.path.exists(local_file_path):
        alt_path = os.path.join(settings.workdir, TMP_SUBDIR, os.path.basename(local_file_path))
        recovered_path = alt_path if os.path.exists(alt_path) else None
        if recovered_path is None:
            recovered_path = _recover_missing_source(local_file_path, file_id, task_id)
        if recovered_path:
            local_file_path = recovered_path
        else:
            logger.error(f"[{task_id}] Local file {local_file_path} not found, cannot embed metadata.")
            log_task_progress(
                task_id,
                "embed_metadata_into_pdf",
                "failure",
                "File not found",
                file_id=file_id,
                detail=(
                    f"Local file not found, cannot embed metadata.\n"
                    f"Tried path: {local_file_path}\n"
                    f"Also tried: {alt_path}"
                ),
            )
            return {"error": "File not found"}

    # Work on a safe copy in a secure temporary directory
    original_file = local_file_path
    # Create a temporary file with the same extension as the original
    _, ext = os.path.splitext(local_file_path)
    tmp_file = tempfile.NamedTemporaryFile(mode="wb", suffix=ext, prefix="processed_", delete=False)
    processed_file = tmp_file.name
    tmp_file.close()

    # Create a safe copy to work on
    signed_file = _signed_source(file_id)
    shutil.copy(signed_file or original_file, processed_file)

    try:
        logger.info(f"[{task_id}] Embedding metadata into {processed_file}...")
        log_task_progress(task_id, "modify_pdf", "in_progress", "Modifying PDF metadata", file_id=file_id)

        # Write into a second temporary file and replace the working copy only
        # once the new PDF is complete. pypdf reads pages lazily, so writing to
        # the file that is still being read would truncate its own input.
        metadata_embedded = True
        try:
            _write_pdf_metadata(processed_file, processed_file + ".out", metadata)
            os.replace(processed_file + ".out", processed_file)
        except Exception as pdf_exc:
            # The document itself is still fine: deliver it without embedded PDF
            # metadata instead of failing the whole pipeline. The metadata is
            # still saved to the database and the JSON sidecar below.
            metadata_embedded = False
            _remove_quietly(processed_file + ".out", task_id)
            shutil.copy(signed_file or original_file, processed_file)
            logger.warning(
                "[%s] Could not embed PDF metadata into %s (%s); continuing without embedded metadata",
                task_id,
                os.path.basename(original_file),
                type(pdf_exc).__name__,
            )
            log_task_progress(
                task_id,
                "modify_pdf",
                "skipped",
                "PDF metadata could not be embedded; delivering the document without it",
                file_id=file_id,
                detail=f"{type(pdf_exc).__name__}: {pdf_exc}",
            )
        else:
            logger.info(f"[{task_id}] Metadata embedded successfully in {processed_file}")
            log_task_progress(task_id, "modify_pdf", "success", "PDF metadata embedded", file_id=file_id)

        if archive_pdf.enabled() and not signed_file:
            _make_archive_copy(processed_file, file_id, task_id)

        # Use the suggested filename from metadata; if not provided, use the original basename.
        # SECURITY: Sanitize filename to prevent path traversal vulnerabilities
        default_name = os.path.splitext(os.path.basename(local_file_path))[0]
        suggested_filename = metadata.get("filename", default_name)
        if not metadata.get("filename"):
            suggested_filename = _name_from_upload(os.path.basename(fallback_name or local_file_path), file_id)
        # Sanitize the filename to remove path separators and dangerous characters
        suggested_filename = sanitize_filename(suggested_filename)
        # Remove any extension and then add .pdf
        suggested_filename = os.path.splitext(suggested_filename)[0]
        # Define the final directory based on settings.workdir and ensure it exists.
        final_dir = os.path.join(settings.workdir, PROCESSED_SUBDIR)
        os.makedirs(final_dir, exist_ok=True)
        # Get a unique filepath in case of collisions using -0001, -0002 suffix format
        final_file_path = _own_processed_path(final_dir, suggested_filename, file_id) or _claim_processed_path(
            final_dir, suggested_filename, task_id
        )

        logger.info(f"[{task_id}] Moving file to: {final_file_path}")
        log_task_progress(
            task_id,
            "move_to_processed",
            "in_progress",
            f"Moving to processed: {os.path.basename(final_file_path)}",
            file_id=file_id,
        )
        _put_in_place(processed_file, final_file_path, file_id)
        # Ensure the temporary file is deleted if it still exists.
        if os.path.exists(processed_file):
            os.remove(processed_file)
        log_task_progress(
            task_id, "move_to_processed", "success", f"Moved to: {os.path.basename(final_file_path)}", file_id=file_id
        )

        # Get the original_file_path from the database
        original_file_path = None
        superseded = None
        with SessionLocal() as db:
            if file_id:
                file_record = db.query(FileRecord).filter_by(id=file_id).first()
                if refile and (
                    not file_record
                    or not has_file_role(file_record, current_ai_owner(), db, minimum_role=FILE_SHARE_ROLE_EDITOR)
                ):
                    raise ValueError("Refile record unavailable")
                if file_record:
                    # The user may have edited again while this task waited in the queue.
                    db.refresh(file_record, with_for_update=True)
                    previous = stored_metadata(file_record)
                    metadata = preserve_edits(previous, metadata)
                    stored = retain_repair_history(file_record, metadata) if metadata else previous
                    repair = stored.get("text_repair")
                    # Publish a reusable PDF only after this repair actually reached
                    # embedding. An older processed_file_path may still be on the row.
                    repaired = bind_repaired_output(file_record, db, repair, original_file, final_file_path)
                    if (
                        fallback_name
                        and not refile
                        and isinstance(repair, dict)
                        and file_record.local_filename
                        and file_record.local_filename != file_record.original_file_path
                        and has_file_role(file_record, current_ai_owner(), db, minimum_role="owner")
                    ):
                        superseded = (Path(settings.workdir) / TMP_SUBDIR / file_record.local_filename, repair)
                    owner_id = file_record.owner_id
                    original_file_path = file_record.original_file_path
                    # Update the processed_file_path in the database
                    file_record.processed_file_path = final_file_path
                    document_versions.add_processed(db, file_record, final_file_path)
                    # Persist extracted text and AI metadata to DB for full-text search / RAG
                    file_record.ocr_text = extracted_text or None
                    if metadata or repaired:
                        try:
                            file_record.ai_metadata = json.dumps(stored, ensure_ascii=False)
                        except Exception as json_exc:
                            logger.warning(f"[{task_id}] Could not serialise ai_metadata: {json_exc}")
                    new_review_item = False
                    if metadata:
                        file_record.document_title = document_title(metadata, file_record.original_filename)
                        if not refile:
                            from app.api.review_queue import enqueue_low_confidence_review

                            review_item = enqueue_low_confidence_review(
                                db,
                                file_record,
                                stored,
                                settings.confidence_review_threshold,
                            )
                            # A row without an id is new; an existing pending item keeps its id.
                            new_review_item = review_item is not None and review_item.id is None
                            if review_item is None:
                                # Recommended structure (#1617): a year file without a reliable date is
                                # reviewed instead of filed under a guessed year.
                                from app.utils.default_tree import enqueue_date_review

                                new_review_item = enqueue_date_review(db, file_record, stored) is not None
                    db.commit()
                    if not refile:
                        from app.utils.attention_items import produce_pending_review, safe_produce

                        safe_produce("review", produce_pending_review, db, file_record)
                    # A relinked old record (#1780) waits in the review list without a push or a webhook.
                    relinked = getattr(file_record, "delivery_suppressed", False) is True
                    if new_review_item and not relinked:
                        from app.utils.attention_push import notify_attention
                        from app.utils.user_notification import EVENT_NEEDS_REVIEW

                        notify_attention(owner_id, EVENT_NEEDS_REVIEW, file_id)
                    logger.info(f"[{task_id}] Updated database with processed_file_path and search fields")

                    if not relinked:
                        _dispatch_metadata_updated_webhook(file_record, metadata, task_id)

                    # Privacy must be decided after searchable content has been
                    # persisted but before the first search-index write.
                    from app.utils.file_privacy import apply_first_matching_privacy_rule

                    if apply_first_matching_privacy_rule(db, file_record):
                        db.commit()

                    # Index into Meilisearch for full-text search (non-blocking, best-effort)
                    try:
                        from app.utils.meilisearch_client import index_document

                        # A file replaced by a complete rescan (#1399) stays out of search.
                        if not isinstance(file_record.superseded_by_id, int):
                            index_document(file_record, extracted_text or "", metadata or {})
                    except Exception as search_exc:
                        logger.warning(f"[{task_id}] Meilisearch indexing failed (non-fatal): {search_exc}")

                    # Cache the detected language on the FileRecord and trigger
                    # default-language translation when the document is in a
                    # different language.
                    detected_lang = metadata.get("language") if metadata else None
                    if not refile and detected_lang and extracted_text and settings.auto_translate_enabled:
                        try:
                            file_record.detected_language = detected_lang
                            db.commit()

                            from app.tasks.translate_to_default_language import translate_to_default_language

                            translate_to_default_language.delay(
                                file_id,
                                extracted_text,
                                detected_lang,
                                owner_id=file_record.owner_id,
                            )
                            logger.info(
                                f"[{task_id}] Queued default-language translation for file {file_id} "
                                f"(detected: {detected_lang})"
                            )
                        except Exception as trans_exc:
                            logger.warning(f"[{task_id}] Could not queue translation task (non-fatal): {trans_exc}")

        if metadata:
            from app.tasks.bank_statements import link_statement_or_payment

            link_statement_or_payment(file_id)

        # Persist the metadata into a JSON file with the same base name.
        # Include file path references for traceability
        logger.info(f"[{task_id}] Persisting metadata to JSON")
        log_task_progress(task_id, "save_metadata_json", "in_progress", "Saving metadata JSON", file_id=file_id)
        json_path = persist_metadata(
            metadata, final_file_path, original_file_path=original_file_path, processed_file_path=final_file_path
        )
        logger.info(f"[{task_id}] Metadata persisted to {json_path}")
        log_task_progress(
            task_id, "save_metadata_json", "success", f"Saved: {os.path.basename(json_path)}", file_id=file_id
        )

        # Trigger the next step: final storage.
        logger.info(f"[{task_id}] Queueing final storage task")
        log_task_progress(
            task_id,
            "embed_metadata_into_pdf",
            "success",
            "Metadata embedded, queuing finalization"
            if metadata_embedded
            else "Metadata saved without embedding into the PDF, queuing finalization",
            file_id=file_id,
            detail=(
                f"Metadata embedded into PDF: {'yes' if metadata_embedded else 'no'}.\n"
                f"Original file: {original_file}\n"
                f"Final file: {final_file_path}\n"
                f"Metadata JSON: {json_path}\n"
                f"Suggested filename: {suggested_filename}.pdf"
            ),
        )
        if refile:
            # Normal finalization also requests AI embeddings. Use just its delivery route.
            from app.tasks.send_to_all import dispatch_document_destinations

            dispatch_document_destinations(final_file_path, owner_id=owner_id, file_id=file_id)
        else:
            finalize_document_storage.delay(original_file, final_file_path, metadata, file_id=file_id)
            if superseded:
                _remove_superseded_input(superseded[0], Path(original_file), superseded[1], task_id)

        # After triggering final storage, delete the original file if it is in workdir/tmp.
        # SECURITY: Use pathlib for safe path validation to prevent path traversal
        workdir_tmp_path = Path(settings.workdir) / TMP_SUBDIR
        try:
            original_file_path = Path(original_file).resolve()
            workdir_tmp_resolved = workdir_tmp_path.resolve()

            # Check if file is within workdir/tmp and exists
            if not refile and original_file_path.is_relative_to(workdir_tmp_resolved) and original_file_path.exists():
                try:
                    original_file_path.unlink()
                    logger.info(f"[{task_id}] Deleted original file from {original_file}")
                except Exception as e:
                    logger.error(f"[{task_id}] Could not delete original file {original_file}: {e}")
        except (ValueError, OSError) as e:
            logger.error(f"[{task_id}] Error validating path for deletion {original_file}: {e}")

        return {
            "file": final_file_path,
            "metadata_file": json_path,
            "status": "Metadata embedded" if metadata_embedded else "Metadata saved without PDF embedding",
        }

    except Exception as e:
        logger.exception(f"[{task_id}] Failed to embed metadata into {processed_file}: {e}")
        log_task_progress(
            task_id,
            "embed_metadata_into_pdf",
            "failure",
            f"Exception: {str(e)}",
            file_id=file_id,
            detail=(
                f"Failed to embed metadata into {processed_file}.\nOriginal file: {original_file}\nException: {str(e)}"
            ),
        )
        # Clean up temporary file in case of error
        if os.path.exists(processed_file):
            try:
                os.remove(processed_file)
                logger.info(f"[{task_id}] Cleaned up temporary file {processed_file}")
            except Exception as cleanup_error:
                logger.error(f"[{task_id}] Could not clean up temporary file {processed_file}: {cleanup_error}")
        return {"error": str(e)}
