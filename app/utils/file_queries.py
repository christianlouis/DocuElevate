"""
Shared file query utilities for filtering files by processing status.

This module contains reusable query logic for filtering FileRecord objects
based on their processing status using the FileProcessingStep table.
"""

import json
import logging
from typing import Any, Optional

from fastapi import Request
from sqlalchemy import JSON, ColumnElement, Subquery, and_, case, cast, func, or_
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord
from app.utils.active_tribe import apply_tribe_view
from app.utils.delivery_status import (
    PROCESSING_STATUS_STEPS,
    STATUS_DELIVERY_INCOMPLETE,
    STATUS_INCOMPLETE,
    STATUS_SUPERSEDED,
    TERMINAL_STEP,
)
from app.utils.meilisearch_client import search_documents
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)

# The documents list takes at most this many full-text hits into account.
FULLTEXT_MATCH_LIMIT = 200
# The list must render even when Meilisearch does not answer.
FULLTEXT_TIMEOUT_SECONDS = 3


def fulltext_match_ids(db: Session, request: Request, term: str) -> list[int]:
    """Return ids of documents whose indexed text or metadata matches ``term``.

    The search is limited to the documents the current user may see: in
    multi-user mode the ids from ``apply_owner_filter`` are passed to
    Meilisearch as an allowlist, as ``/api/search`` does. Returns an empty list
    when full-text search is switched off, not reachable or finds nothing, so
    the caller can fall back to the file name alone.
    """
    if not settings.enable_search or len(term) < 2:
        return []

    accessible_ids: list[int] | None = None
    if settings.multi_user_enabled:
        accessible_ids = [
            row[0]
            for row in apply_tribe_view(apply_owner_filter(db.query(FileRecord.id), request), request)
            .order_by(FileRecord.id.asc())
            .all()
        ]
        if not accessible_ids:
            return []

    try:
        result = search_documents(
            term,
            file_ids=accessible_ids,
            matching_strategy="all",
            per_page=FULLTEXT_MATCH_LIMIT,
            timeout=FULLTEXT_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # the list must not fail because the search index does
        logger.warning("Full-text search for the documents list failed: %s", type(exc).__name__)
        return []

    ids: list[int] = []
    for hit in result.get("results", []):
        try:
            ids.append(int(hit["file_id"]))
        except (KeyError, TypeError, ValueError):
            continue
    return ids


def contains_text(column: Any, word: str) -> ColumnElement[bool]:
    """Case-insensitive "contains" that treats ``%`` and ``_`` as text.

    SQLite only folds ASCII letters, so words with umlauts are also tried in their usual spellings.
    """
    spellings = {word} if word.isascii() else {word, word.lower(), word.upper(), word.capitalize()}
    return or_(*(column.icontains(spelling, autoescape=True) for spelling in sorted(spellings)))


def database_text_match(term: str) -> ColumnElement[bool]:
    """Match documents that contain every word of ``term`` in their name, title or recognised text.

    Used when no full-text index is configured, for example in the one-container install. It reads
    the text column row by row, which is fine for a home archive but has no ranking.
    """
    columns = (FileRecord.original_filename, FileRecord.document_title, FileRecord.ocr_text)
    return and_(*(or_(*(contains_text(column, word) for column in columns)) for word in term.split()))


def apply_search_filter(query: Query, db: Session, request: Request, search: Optional[str]) -> Query:
    """Filter a FileRecord query by one search term: file name or full text.

    A document matches when its original file name contains the term, when the
    term is the number on its paper original, or when
    the full-text index (OCR text, title, tags, sender, ...) finds the term in
    it. When full-text search is switched off, the database looks for the words
    in name, title and recognised text. When the index is on but does not
    answer, only the file name is searched.

    ``query`` must already be scoped with ``apply_owner_filter``. The full-text
    ids only widen the match inside that scope; they never add documents the
    user may not see.
    """
    term = (search or "").strip()
    if not term:
        return query

    from app.services.paper_originals import has_paper_number

    name_match = or_(FileRecord.original_filename.ilike(f"%{term}%"), has_paper_number(term))
    if not settings.enable_search:
        return query.filter(or_(name_match, database_text_match(term)))
    ids = fulltext_match_ids(db, request, term)
    if ids:
        return query.filter(or_(name_match, FileRecord.id.in_(ids)))
    return query.filter(name_match)


def metadata_text(db: Session, key: str) -> Any | None:
    """Return the value of *key* in the stored metadata as a text column, or ``None`` before PostgreSQL 16.

    Older PostgreSQL cannot safely cast malformed legacy text to JSON.

    PostgreSQL accepts an escaped NUL character as ``json`` but fails as soon as a value is read, and one such
    document would break the query for all of them. The stricter ``jsonb`` check finds it; it is then read without
    that character.
    """
    raw = FileRecord.ai_metadata
    dialect = db.get_bind().dialect
    if dialect.name != "postgresql":
        return func.json_extract(case((func.json_valid(raw), raw), else_="{}"), f"$.{key}")
    if (dialect.server_version_info or ()) < (16,):
        return None
    clean = func.replace(raw, "\\u0000", "")
    readable = case(
        (func.pg_input_is_valid(raw, "jsonb"), raw), (func.pg_input_is_valid(clean, "jsonb"), clean), else_="{}"
    )
    return cast(readable, JSON)[key].as_string()


def apply_tag_filter(query: Query, db: Session, tags: str | None) -> Query:
    """Search only the tags of owner-scoped files, never private OCR history."""
    terms = [term.strip() for term in (tags or "").split(",") if term.strip()]
    if not terms:
        return query

    raw = FileRecord.ai_metadata
    labels = metadata_text(db, "tags")
    if labels is None:
        # Older PostgreSQL cannot safely cast malformed legacy text to JSON.
        ids = []
        rows = query.with_entities(FileRecord.id, raw).filter(raw.contains('"tags"')).yield_per(200)
        for file_id, value in rows:
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                continue
            labels = parsed.get("tags") if isinstance(parsed, dict) else None
            if isinstance(labels, (str, list)) and all(term.casefold() in str(labels).casefold() for term in terms):
                ids.append(file_id)
        return query.filter(FileRecord.id.in_(ids))

    for term in terms:
        query = query.filter(labels.icontains(term, autoescape=True))
    return query


def _processing_failures(db: Session, processing_step: ColumnElement[bool]) -> Subquery:
    """Subquery of file ids with a failed processing (non-delivery) step."""
    return (
        db.query(FileProcessingStep.file_id)
        .filter(processing_step, FileProcessingStep.status == "failure")
        .distinct()
        .subquery()
    )


def apply_status_filter(query: Query, db: Session, status: Optional[str]) -> Query:
    """
    Apply status filter to a FileRecord query using FileProcessingStep table.

    This function modifies a SQLAlchemy query to filter files based on their
    processing status by examining associated FileProcessingStep entries.

    Only tracks "real" processing steps that represent user-facing status:
    - Main steps: create_file_record, check_text, extract_text, process_with_ocr,
                  process_with_azure_document_intelligence (legacy), extract_metadata_with_gpt,
                  embed_metadata_into_pdf, finalize_document_storage, send_to_all_destinations
    - Delivery steps: upload_to_*

    Diagnostic/internal steps (poll_task, upload_file, set_custom_fields, etc.) are ignored
    as they may not complete properly and don't affect the actual status.

    Args:
        query: The base SQLAlchemy query for FileRecord objects
        db: Database session for creating subqueries
        status: Status filter to apply. Valid values:
            - "pending": Files with no real FileProcessingStep entries
            - "processing": Files with in_progress real steps
            - "failed": Files whose processing failed (delivery failures excluded)
            - "delivery_incomplete": Processed files with at least one failed destination
            - "completed": Files with all real steps success/skipped
            - "incomplete": Files whose page numbering shows missing pages
            - "superseded": Files replaced by a complete rescan (only shown with this filter)
            - None: No status filter

        Files replaced by a complete rescan (#1399) are left out unless ``status`` is "superseded".

    Returns:
        Modified query with status filter applied

    Examples:
        >>> query = db.query(FileRecord)
        >>> query = apply_status_filter(query, db, "completed")
        >>> files = query.all()
    """
    if status == STATUS_SUPERSEDED:
        return query.filter(FileRecord.superseded_by_id.isnot(None))
    query = query.filter(FileRecord.superseded_by_id.is_(None))
    if not status:
        return query

    processing_steps = set(PROCESSING_STATUS_STEPS)

    # Add check_for_duplicates if deduplication is enabled
    if settings.enable_deduplication:
        processing_steps.add("check_for_duplicates")

    delivery_step = FileProcessingStep.step_name.startswith("upload_to_", autoescape=True)
    processing_step = FileProcessingStep.step_name.in_(processing_steps)

    # Filter to only real steps
    real_steps_subq = db.query(FileProcessingStep).filter(or_(processing_step, delivery_step))

    if status == "pending":
        # Files with no real steps (never started processing)
        subq = real_steps_subq.distinct().subquery()
        query = query.filter(~FileRecord.id.in_(db.query(subq.c.file_id)))
    elif status == "processing":
        # Files with in_progress real steps
        subq = real_steps_subq.filter(FileProcessingStep.status == "in_progress").distinct().subquery()
        query = query.filter(FileRecord.id.in_(db.query(subq.c.file_id)))
    elif status == "failed":
        # Processing failed: needs a person. Delivery failures are reported as
        # "delivery_incomplete" instead.
        subq = _processing_failures(db, processing_step)
        query = query.filter(FileRecord.id.in_(db.query(subq.c.file_id)))
    elif status == STATUS_DELIVERY_INCOMPLETE:
        # Processed, but at least one destination failed and nothing is running.
        failed_delivery = (
            db.query(FileProcessingStep.file_id)
            .filter(delivery_step, FileProcessingStep.status == "failure")
            .distinct()
            .subquery()
        )
        running = (
            real_steps_subq.filter(FileProcessingStep.status == "in_progress")
            .with_entities(FileProcessingStep.file_id)
            .distinct()
            .subquery()
        )
        processing_failed = _processing_failures(db, processing_step)
        query = (
            query.filter(FileRecord.is_duplicate.is_(False))
            .filter(FileRecord.id.in_(db.query(failed_delivery.c.file_id)))
            .filter(~FileRecord.id.in_(db.query(processing_failed.c.file_id)))
            .filter(~FileRecord.id.in_(db.query(running.c.file_id)))
        )
    elif status == "completed":
        # Files where all real steps are either success or skipped (no failures or in_progress)
        # and the terminal send_to_all_destinations step has been recorded.
        # Excluding the terminal-step requirement allows files that only completed the
        # first few pipeline stages to be falsely labelled as "completed".
        # Exclude duplicates from completed
        query = query.filter(FileRecord.is_duplicate.is_(False))

        # Get files that have real steps
        files_with_real_steps = real_steps_subq.distinct().subquery()

        # Get files with failures or in_progress on real steps
        files_with_issues = (
            real_steps_subq.filter(
                or_(FileProcessingStep.status == "failure", FileProcessingStep.status == "in_progress")
            )
            .distinct()
            .subquery()
        )

        # Get files that have the terminal processing step recorded
        files_with_terminal_step = (
            db.query(FileProcessingStep.file_id)
            .filter(FileProcessingStep.step_name == TERMINAL_STEP)
            .distinct()
            .subquery()
        )

        # Select files with real steps, no issues, and terminal step present
        query = (
            query.filter(FileRecord.id.in_(db.query(files_with_real_steps.c.file_id)))
            .filter(~FileRecord.id.in_(db.query(files_with_issues.c.file_id)))
            .filter(FileRecord.id.in_(db.query(files_with_terminal_step.c.file_id)))
        )
    elif status == "duplicate":
        # Files marked as duplicates
        query = query.filter(FileRecord.is_duplicate.is_(True))
    elif status == STATUS_INCOMPLETE:
        # Page numbering shows missing pages (#1399)
        query = query.filter(FileRecord.page_completeness == "incomplete")

    return query


def apply_destination_filter(query: Query, db: Session, destination: Optional[str], status: Optional[str]) -> Query:
    """Filter files by destination.

    With ``status == "delivery_incomplete"`` this returns the files whose delivery to
    ``destination`` failed. Otherwise it returns the files delivered there successfully.

    Args:
        query: The base SQLAlchemy query for FileRecord objects
        db: Database session for creating subqueries
        destination: Destination key, e.g. ``dropbox`` or ``user_integration_12``
        status: The status filter in use, if any

    Returns:
        Modified query
    """
    if not destination:
        return query
    wanted = "failure" if status == STATUS_DELIVERY_INCOMPLETE else "success"
    subq = (
        db.query(FileProcessingStep.file_id)
        .filter(
            FileProcessingStep.step_name == f"upload_to_{destination}",
            FileProcessingStep.status == wanted,
        )
        .distinct()
        .subquery()
    )
    return query.filter(FileRecord.id.in_(db.query(subq.c.file_id)))
