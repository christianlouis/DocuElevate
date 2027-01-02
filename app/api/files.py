"""
File-related API endpoints
"""

import hashlib
import io
import json
import logging
import math
import mimetypes
import os
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, List, Literal, Optional, cast

import aiofiles
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import JSONResponse, Response, StreamingResponse
from limits import RateLimitItemPerMinute
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, PrivateAttr, SecretStr, StrictBool, ValidationError
from sqlalchemy import asc, desc, or_
from sqlalchemy.orm import Query as OrmQuery
from sqlalchemy.orm import Session, load_only
from starlette.concurrency import run_in_threadpool

from app.api.pdf_passwords import (
    auto_save_enabled,
    current_vault_account_id,
    owned_password,
    password_write_lock,
    prepare_password,
    remember_verified_password,
)
from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.middleware.rate_limit import _get_auth_limiter
from app.middleware.upload_rate_limit import require_upload_rate_limit
from app.models import (
    FILE_SHARE_ROLE_EDITOR,
    ArrivalStamp,
    BulkOperation,
    DocumentReviewItem,
    FileProcessingStep,
    FileRecord,
    PrivacyRuleModel,
    ProcessingLog,
    TribeMembership,
)
from app.services.matters import follow_owner
from app.services.paper_originals import follow_letter, has_paper_number
from app.tasks.agent_sidecar import property_memberships, queue_property_index, queue_sidecar_refresh
from app.tasks.batch_tasks import _reprocess_source_path
from app.tasks.convert_to_pdf import convert_to_pdf
from app.tasks.process_document import process_document
from app.utils import text_repair, trash, trashed_copies
from app.utils.active_tribe import apply_tribe_view, upload_target
from app.utils.agent_access import require_content, token_withholds_content
from app.utils.ai_quality import levels, quality_info
from app.utils.allowed_types import ALLOWED_EXTENSIONS, ALLOWED_MIME_TYPES, IMAGE_MIME_TYPES, require_upload_conversion
from app.utils.attention import CAUSE_PASSWORD, build_failed_list, close_delivery_questions
from app.utils.attention_items import KIND_REVIEW, close_for_file
from app.utils.audit_service import record_change
from app.utils.document_facts import only_payment
from app.utils.document_summary import build_document_summary, build_text_excerpt, label_destinations
from app.utils.document_versions import stored_file
from app.utils.einvoice_pdf import invoice_xml_from_file, is_xml
from app.utils.file_kind import conversion_extension, detect_content_type
from app.utils.file_metadata import MetadataPatch, apply_metadata_patch, stored_metadata
from app.utils.file_operations import hash_file
from app.utils.file_privacy import apply_privacy_decision, queue_privacy_reconciliation
from app.utils.file_queries import apply_destination_filter, apply_status_filter, apply_tag_filter
from app.utils.file_status import get_files_processing_status, pending_status_dict
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import DEFAULT_LANGUAGE, detect_language, get_language_info, translate
from app.utils.input_validation import validate_search_query, validate_sort_field, validate_sort_order
from app.utils.kept_originals import documents_relying_on, letters_from, stored_original
from app.utils.metadata_learning import record_corrections
from app.utils.money import parse_money
from app.utils.pdf_delivery import discard_delivery_copies, stored_delivery_source
from app.utils.pdf_unlock import (
    UNLOCKED_SUFFIX,
    PasswordUnavailableError,
    PdfNotEncryptedError,
    UnlockQueueError,
    WrongPdfPasswordError,
    check_saved_for_request,
    guess_for_request,
    publish_staged_unlock,
    read_saved_password,
    record_password_use,
    saved_passwords,
    unlock_pdf,
    unlocked_target,
)
from app.utils.preview_media import safe_preview_media_type
from app.utils.privacy_rules import SINGLE_USER_PRIVACY_OWNER, match_rule_to_file
from app.utils.processing_logs import delete_password_logs, visible_processing_logs
from app.utils.protection import LEVEL_E, LevelNotAllowed, set_manual_level
from app.utils.sent_files import name_of
from app.utils.start_page import invalidate_attention_counts, own_files
from app.utils.topic_folders import FALLBACK_TOPIC, topics_for_file
from app.utils.upcoming import invalidate_upcoming_counts
from app.utils.upload_priority import bulk_reprocess, redelivery_owner
from app.utils.user_scope import (
    apply_owner_filter,
    get_current_owner_id,
    get_document_upload_owner_id,
    get_file_role,
    has_file_role,
)
from app.utils.workdir_capacity import ensure_intake_capacity

# Set up logging
logger = logging.getLogger(__name__)

router = APIRouter()

DbSession = Annotated[Session, Depends(get_db)]


def _detach_processing_history(db: Session, file_ids: list[int]) -> None:
    """Release processing foreign keys for entries that passed ownership and hold checks."""
    delete_password_logs(db, file_ids)
    db.query(ProcessingLog).filter(ProcessingLog.file_id.in_(file_ids)).update(
        {ProcessingLog.file_id: None}, synchronize_session=False
    )
    db.query(FileProcessingStep).filter(FileProcessingStep.file_id.in_(file_ids)).delete(synchronize_session=False)


def _delete_vector_chunks(file_records: list[FileRecord]) -> None:
    """Remove derived Qdrant data with owner-scoped filters before DB deletion."""
    if not settings.vector_index_enabled or not file_records:
        return
    from collections import defaultdict

    from app.utils.vector_index import QdrantVectorIndex

    documents_by_owner: dict[str | None, list[int]] = defaultdict(list)
    for record in file_records:
        documents_by_owner[record.owner_id].append(record.id)
    index = QdrantVectorIndex()
    for owner_id, document_ids in documents_by_owner.items():
        index.delete_documents(document_ids, owner_id=owner_id)


class BulkPipelineAssignment(BaseModel):
    """Request body for assigning selected files to a processing pipeline."""

    file_ids: list[int] = Field(..., min_length=1)
    pipeline_id: int | None = Field(default=None, ge=1)


class BulkTagRequest(BaseModel):
    """Request body for applying tags to selected files."""

    file_ids: list[int] = Field(..., min_length=1)
    tags: list[str] = Field(..., min_length=1)
    mode: Literal["add", "replace"] = "add"


class FilePrivacyRequest(BaseModel):
    """Owner-controlled document privacy state."""

    is_private: bool


def _bulk_action_status(
    action: str,
    updated_count: int,
    updated_ids: list[int],
    operation_id: str | None = None,
) -> dict:
    """Build a consistent status object for bulk file operations."""
    status_payload = {
        "action": action,
        "state": "completed",
        "updated_count": updated_count,
        "updated_ids": updated_ids,
    }
    if operation_id:
        status_payload["operation_id"] = operation_id
    return status_payload


def _record_bulk_operation(
    db: Session,
    request: Request,
    action: str,
    total_items: int,
    *,
    state: str,
    completed_items: int = 0,
    failed_items: int = 0,
    task_ids: list[str] | None = None,
    result: dict | None = None,
) -> BulkOperation:
    operation = BulkOperation(
        id=str(uuid.uuid4()),
        owner_id=get_current_owner_id(request),
        action=action,
        state=state,
        total_items=total_items,
        completed_items=completed_items,
        failed_items=failed_items,
        task_ids=json.dumps(task_ids or []),
        result=json.dumps(result or {}, ensure_ascii=False),
    )
    db.add(operation)
    return operation


def _serialize_bulk_operation(operation: BulkOperation) -> dict:
    return {
        "operation_id": operation.id,
        "action": operation.action,
        "state": operation.state,
        "total_items": operation.total_items,
        "completed_items": operation.completed_items,
        "failed_items": operation.failed_items,
        "created_at": operation.created_at.isoformat() if operation.created_at else None,
        "updated_at": operation.updated_at.isoformat() if operation.updated_at else None,
    }


def _record_upload_operation(db: Session, request: Request, task_ids: list[str]) -> str | None:
    """Persist owner-scoped upload tracking without making upload success depend on it."""
    try:
        operation = _record_bulk_operation(
            db,
            request,
            "upload",
            len(task_ids),
            state="queued",
            task_ids=task_ids,
        )
        db.commit()
        return operation.id
    except Exception:
        db.rollback()
        logger.exception("Could not persist upload progress operation")
        return None


@router.delete("/files/{file_id}/privacy/override")
@require_login
def clear_file_privacy_override(request: Request, file_id: int, db: DbSession):
    """Return a file to owner-scoped automatic privacy handling."""
    owner_id = get_current_owner_id(request)
    file_record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
    if file_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    if get_file_role(file_record, owner_id, db) != "owner":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the file owner can change privacy")

    matched_rule = None
    matched_evidence = None
    privacy_owner_id = owner_id or SINGLE_USER_PRIVACY_OWNER
    rules = (
        db.query(PrivacyRuleModel)
        .filter(PrivacyRuleModel.owner_id == privacy_owner_id, PrivacyRuleModel.enabled.is_(True))
        .order_by(PrivacyRuleModel.priority.desc(), PrivacyRuleModel.id)
        .all()
    )
    for rule in rules:
        match = match_rule_to_file(rule, file_record)
        if match.matched:
            matched_rule = rule
            matched_evidence = match
            break

    apply_privacy_decision(
        db,
        file_record,
        is_private=matched_rule is not None,
        source="rule" if matched_rule else "automatic",
        manual_override=None,
        rule=matched_rule,
        match=matched_evidence,
        decision_owner_id=privacy_owner_id,
    )
    db.commit()
    db.refresh(file_record)
    queue_privacy_reconciliation([cast(int, file_record.id)])
    # A private document's companion file loses its description (#1578).
    queue_sidecar_refresh(cast(int, file_record.id), db)
    return {
        "file_id": file_record.id,
        "is_private": file_record.is_private,
        "mode": "automatic",
        "matched_rule_id": matched_rule.id if matched_rule else None,
    }


@router.get("/bulk-operations/{operation_id}")
@require_login
def get_bulk_operation(request: Request, operation_id: str, db: DbSession):
    """Return recoverable progress for a previously initiated bulk action."""
    operation = db.query(BulkOperation).filter(BulkOperation.id == operation_id).first()
    if not operation:
        raise HTTPException(status_code=404, detail="Bulk operation not found")

    owner_id = get_current_owner_id(request)
    user = request.session.get("user")
    is_admin = isinstance(user, dict) and bool(user.get("is_admin"))
    # Upload progress may include a failure that happened before a FileRecord
    # existed.  It therefore remains strictly bound to the uploading owner;
    # platform-admin status is not a cross-tenant bypass.
    if operation.action == "upload" and operation.owner_id != owner_id:
        raise HTTPException(status_code=404, detail="Bulk operation not found")
    if operation.action != "upload" and not is_admin and operation.owner_id != owner_id:
        raise HTTPException(status_code=404, detail="Bulk operation not found")

    task_ids = json.loads(operation.task_ids or "[]")
    if operation.state in {"queued", "running"} and task_ids:
        from app.celery_app import celery

        results = [celery.AsyncResult(task_id) for task_id in task_ids]
        recorded_result = json.loads(operation.result or "{}")
        enqueue_failures = len(recorded_result.get("errors", []))
        successful_results = sum(result.successful() for result in results)
        failed_results = sum(result.failed() for result in results)
        if operation.action == "upload":
            # Conversion failures intentionally return None after logging a
            # user-safe error, so Celery calls them successful unless we treat
            # a terminal None result as a failed intake.
            failed_results += sum(result.successful() and result.result is None for result in results)
            successful_results -= sum(result.successful() and result.result is None for result in results)
        operation.completed_items = successful_results
        operation.failed_items = enqueue_failures + failed_results
        ready_items = sum(result.ready() for result in results)
        operation.state = "completed" if ready_items == len(results) else "running"
        db.commit()
        db.refresh(operation)

    payload = _serialize_bulk_operation(operation)
    if operation.action == "upload":
        task_ids = json.loads(operation.task_ids or "[]")
        accessible_ids = apply_owner_filter(db.query(FileRecord.id), request).subquery()
        payload["file_ids"] = [
            row[0]
            for row in (
                db.query(ProcessingLog.file_id)
                .filter(
                    ProcessingLog.task_id.in_(task_ids),
                    ProcessingLog.file_id.in_(db.query(accessible_ids.c.id)),
                )
                .distinct()
                .all()
            )
        ]
    return payload


def _normalize_tags(tags: list[str]) -> list[str]:
    """Trim and deduplicate tag names while preserving the first spelling."""
    normalized: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        clean = tag.strip()
        if not clean:
            continue
        key = clean.casefold()
        if key not in seen:
            normalized.append(clean)
            seen.add(key)
    if not normalized:
        raise HTTPException(status_code=422, detail="At least one non-empty tag is required")
    return normalized


def _metadata_with_tags(file_record: FileRecord, tags: list[str], mode: Literal["add", "replace"]) -> dict:
    """Return updated metadata with normalized tags."""
    try:
        metadata = json.loads(file_record.ai_metadata or "{}")
    except json.JSONDecodeError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}

    existing = metadata.get("tags", [])
    if isinstance(existing, str):
        existing_tags = [tag.strip() for tag in existing.split(",") if tag.strip()]
    elif isinstance(existing, list):
        existing_tags = [str(tag).strip() for tag in existing if str(tag).strip()]
    else:
        existing_tags = []

    if mode == "replace":
        metadata["tags"] = tags
        return metadata

    merged = _normalize_tags([*existing_tags, *tags])
    metadata["tags"] = merged
    return metadata


def get_limiter():
    """Get the limiter from app state."""
    from app.main import app

    return app.state.limiter


@router.get("/files")
@require_login
def list_files_api(
    request: Request,
    db: DbSession,
    page: int = Query(1, ge=1, description="Page number"),
    per_page: int = Query(25, ge=1, le=200, description="Items per page"),
    sort_by: str = Query(
        "created_at",
        description="Sort field: id, original_filename, file_size, mime_type, created_at, status",
    ),
    sort_order: str = Query("desc", description="Sort order: asc or desc"),
    search: Optional[str] = Query(None, description="Search in filename"),
    mime_type: Optional[str] = Query(None, description="Filter by MIME type"),
    status: Optional[str] = Query(
        None,
        description=(
            "Filter by status (pending, processing, completed, failed, delivery_incomplete, duplicate, "
            "incomplete, superseded). Files replaced by a rescan are only listed with status=superseded."
        ),
    ),
    date_from: Optional[str] = Query(None, description="Filter files created on or after this date (ISO 8601)"),
    date_to: Optional[str] = Query(None, description="Filter files created on or before this date (ISO 8601)"),
    storage_provider: Optional[str] = Query(
        None,
        description="Filter by destination (e.g. dropbox, s3). With status=delivery_incomplete: failed there.",
    ),
    tags: Optional[str] = Query(None, description="Filter by tag (comma-separated for multiple, AND logic)"),
):
    """
    Returns a paginated JSON list of FileRecord entries with processing status.
    Supports server-side sorting, filtering, and searching.

    Query Parameters:
    - page: Page number (default: 1)
    - per_page: Items per page (default: 25, max: 200)
    - sort_by: Field to sort by (default: created_at)
    - sort_order: asc or desc (default: desc)
    - search: Search in filename
    - mime_type: Filter by MIME type
    - status: Filter by status (pending, processing, completed, failed, delivery_incomplete, duplicate,
      incomplete, superseded). ``incomplete`` lists files whose page numbering shows missing pages.
      Files replaced by a complete rescan are left out unless ``status=superseded``.
      ``failed`` means processing failed; a document that was processed but not delivered to every
      destination is ``delivery_incomplete``.
    - date_from: Filter files created on or after this date (ISO 8601, e.g. 2026-01-01)
    - date_to: Filter files created on or before this date (ISO 8601, e.g. 2026-12-31)
    - storage_provider: Filter by destination (e.g. dropbox, s3, google_drive). Combined with
      ``status=delivery_incomplete`` it returns the files whose delivery to that destination failed.
    - tags: Filter by tags (comma-separated, AND logic)

    Example response:
    {
      "files": [...],
      "pagination": {
        "page": 1,
        "per_page": 25,
        "total": 150,
        "pages": 6,
        "next": "http://host/api/files?page=2",
        "previous": null
      }
    }
    """
    # Validate and sanitize query parameters
    validate_sort_field(sort_by)
    validate_sort_order(sort_order)
    search = validate_search_query(search)

    # Start with base query, scoped to the current user in multi-user mode
    query = db.query(FileRecord)
    query = apply_tribe_view(apply_owner_filter(query, request), request)

    # Apply search filter
    if search:
        pattern = f"%{search}%"
        query = query.filter(
            or_(
                FileRecord.original_filename.ilike(pattern),
                FileRecord.document_title.ilike(pattern),
                has_paper_number(search),
            )
        )

    # Apply MIME type filter
    if mime_type:
        query = query.filter(FileRecord.mime_type == mime_type)

    # Apply date range filters
    if date_from:
        try:
            dt_from = datetime.fromisoformat(date_from).replace(tzinfo=timezone.utc)
            query = query.filter(FileRecord.created_at >= dt_from)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail="Invalid date_from format. Use ISO 8601 (e.g. 2026-01-01)",
            )

    if date_to:
        try:
            dt_to = datetime.fromisoformat(date_to).replace(tzinfo=timezone.utc)
            query = query.filter(FileRecord.created_at <= dt_to)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail="Invalid date_to format. Use ISO 8601 (e.g. 2026-12-31)",
            )

    # Apply destination filter: delivered there, or (with status=delivery_incomplete) failed there
    query = apply_destination_filter(query, db, storage_provider, status)

    query = apply_tag_filter(query, db, tags)

    # Apply status filter (before pagination for correct counts)
    query = apply_status_filter(query, db, status)

    # Get total count before pagination (after all filters)
    total_items = query.count()

    # Apply sorting
    sort_column = {
        "id": FileRecord.id,
        "original_filename": FileRecord.original_filename,
        "file_size": FileRecord.file_size,
        "mime_type": FileRecord.mime_type,
        "created_at": FileRecord.created_at,
    }.get(sort_by, FileRecord.created_at)

    if sort_order == "asc":
        query = query.order_by(asc(sort_column))
    else:
        query = query.order_by(desc(sort_column))

    # Apply pagination
    offset = (page - 1) * per_page
    files = query.offset(offset).limit(per_page).all()

    # Get processing status for all files efficiently
    file_ids = [f.id for f in files]
    statuses = get_files_processing_status(db, file_ids)

    # Build result with processing status
    result = []
    for f in files:
        result.append(
            {
                "id": f.id,
                "filehash": f.filehash,
                "original_filename": f.original_filename,
                "local_filename": f.local_filename,
                "file_size": f.file_size,
                "mime_type": f.mime_type,
                "legal_hold": f.legal_hold,
                "is_private": f.is_private,
                "privacy_manual_override": f.privacy_manual_override,
                "protection_level": f.protection_level,
                "page_completeness": f.page_completeness,
                "superseded_by_id": f.superseded_by_id,
                "created_at": f.created_at.isoformat() if f.created_at else None,
                "processing_status": statuses.get(f.id) or pending_status_dict(),
                **_list_summary(f),
            }
        )

    # Calculate pagination info
    total_pages = (total_items + per_page - 1) // per_page

    # Build next / previous page URLs by replacing the page query parameter
    next_url = str(request.url.include_query_params(page=page + 1)) if page < total_pages else None
    previous_url = str(request.url.include_query_params(page=page - 1)) if page > 1 else None

    return {
        "files": result,
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total_items,
            "pages": total_pages,
            "next": next_url,
            "previous": previous_url,
        },
    }


def _list_summary(file_record: FileRecord) -> dict[str, str | None]:
    """Return the AI title, document type and sender shown in file lists.

    The mobile app shows these instead of machine file names such as
    ``scan_1734….jpg``.  Values are ``None`` until metadata extraction ran.
    """
    try:
        metadata = json.loads(file_record.ai_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}

    def clean(value: object) -> str | None:
        if not isinstance(value, str):
            return None
        text = value.strip()
        return text if text and text.casefold() not in {"unknown", "unbekannt", "n/a"} else None

    return {
        "document_title": clean(metadata.get("title")) or clean(file_record.document_title),
        "document_type": clean(metadata.get("document_type")),
        "sender": clean(metadata.get("absender")),
    }


def _get_file_processing_status(db: Session, file_id: int) -> dict:
    """
    Deprecated: Use app.utils.file_status.get_file_processing_status instead.
    Kept for backward compatibility with file detail endpoint.
    """
    from app.utils.file_status import get_file_processing_status

    return get_file_processing_status(db, file_id)


@router.get("/files/{file_id}")
@require_login
def get_file_details(request: Request, file_id: int, db: DbSession):
    """
    Get detailed information about a specific file including processing history.
    """
    # Find the file record, scoped to the current user in multi-user mode
    query = db.query(FileRecord).filter(FileRecord.id == file_id)
    query = apply_owner_filter(query, request)
    file_record = query.first()

    if not file_record:
        raise HTTPException(status_code=404, detail=f"File record with ID {file_id} not found")

    # Get processing logs
    logs = (
        visible_processing_logs(db, request)
        .filter(ProcessingLog.file_id == file_id)
        .order_by(ProcessingLog.timestamp.desc())
        .all()
    )

    # Build log list
    log_list = []
    for log in logs:
        log_list.append(
            {
                "id": log.id,
                "task_id": log.task_id,
                "step_name": log.step_name,
                "status": log.status,
                "message": log.message,
                "timestamp": log.timestamp.isoformat() if log.timestamp else None,
            }
        )

    # Get processing status
    processing_status = _get_file_processing_status(db, file_id)

    # ``local_filename`` is the temporary working copy and is intentionally
    # removed after finalization.  Report the immutable archive copy as the
    # original once it exists, while retaining the working-copy fallback for
    # documents that are still processing or predate ``original_file_path``.
    original_path = file_record.original_file_path or file_record.local_filename
    files_on_disk = {
        "original": bool(original_path and os.path.exists(original_path)),
        "processed": bool(file_record.processed_file_path and os.path.exists(file_record.processed_file_path)),
    }

    # User-facing view of the document: what it is and where it was delivered.
    destinations = label_destinations(
        db,
        file_record,
        list(processing_status.get("destinations") or []),
        viewer_id=get_current_owner_id(request),
        locale=_metadata_locale(request),
    )
    quality = quality_info(db, [file_record])[file_id]

    return {
        "file": {
            "id": file_record.id,
            "filehash": file_record.filehash,
            "original_filename": file_record.original_filename,
            "local_filename": file_record.local_filename,
            "file_size": file_record.file_size,
            "mime_type": file_record.mime_type,
            "legal_hold": file_record.legal_hold,
            "is_private": file_record.is_private,
            "privacy_manual_override": file_record.privacy_manual_override,
            "protection_level": file_record.protection_level,
            "protection_level_source": file_record.protection_level_source,
            "created_at": (file_record.created_at.isoformat() if file_record.created_at else None),
        },
        "processing_status": processing_status,
        "logs": log_list,
        "files_on_disk": files_on_disk,
        "document": build_document_summary(file_record),
        "quality_level": quality["quality_level"],
        "next_quality_level": quality["next_quality_level"],
        "destinations": destinations,
        **(
            {"text_excerpt": None, "text_length": 0}
            if token_withholds_content(request, file_record)
            else build_text_excerpt(file_record)
        ),
    }


@router.put("/files/{file_id}/privacy")
@require_login
def set_file_privacy(request: Request, file_id: int, body: FilePrivacyRequest, db: DbSession):
    """Set the canonical privacy flag; only the document owner may do so."""
    owner_id = get_current_owner_id(request)
    file_record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
    if file_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    if get_file_role(file_record, owner_id, db) != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the file owner can change privacy",
        )
    if not settings.multi_user_enabled and file_record.owner_id is None and body.is_private:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Assign an owner before marking this document private",
        )

    if file_record.protection_level == LEVEL_E and not body.is_private:
        raise HTTPException(status_code=409, detail=translate("protection.locked", _metadata_locale(request)))

    revoked_links = apply_privacy_decision(
        db,
        file_record,
        is_private=body.is_private,
        source="manual",
        manual_override=body.is_private,
        decision_owner_id=owner_id or SINGLE_USER_PRIVACY_OWNER,
    )
    db.commit()
    db.refresh(file_record)
    queue_privacy_reconciliation([cast(int, file_record.id)])
    logger.info(
        "File privacy changed: file_id=%s is_private=%s revoked_links=%s",
        file_id,
        body.is_private,
        revoked_links,
    )
    return {"file_id": file_record.id, "is_private": file_record.is_private}


class ProtectionLevelRequest(BaseModel):
    """The protection level a person chose for a document."""

    level: Literal["A", "B", "C", "D1", "D2", "E"]


@router.put("/files/{file_id}/protection-level")
@require_login
def set_protection_level(request: Request, file_id: int, body: ProtectionLevelRequest, db: DbSession) -> dict[str, Any]:
    """Set the protection level (#1577). Anyone who sees the document may raise it, only its owner lowers it."""
    file_record = (
        apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).with_for_update().first()
    )
    if file_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    actor = get_current_owner_id(request)
    is_owner = get_file_role(file_record, actor, db) == "owner"
    before = file_record.protection_level
    if body.level == LEVEL_E and file_record.owner_id is None and settings.multi_user_enabled:
        # Private without an owner would mean that nobody can open it any more.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=translate("protection.needs_owner", _metadata_locale(request)),
        )
    try:
        set_manual_level(db, file_record, body.level, is_owner=is_owner, actor=actor)
    except LevelNotAllowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=translate("protection.only_owner_lowers", _metadata_locale(request)),
        ) from None
    db.commit()
    if body.level == LEVEL_E:
        queue_privacy_reconciliation([file_id])
    queue_sidecar_refresh(file_id, db)
    logger.info("Protection level changed: file_id=%s from=%s to=%s", file_id, before, body.level)
    return {
        "file_id": file_id,
        "protection_level": body.level,
        "protection_level_source": "manual",
        # Someone else who sets E no longer sees the document afterwards.
        "still_visible": is_owner or body.level != LEVEL_E,
    }


class TrashSelection(BaseModel):
    """Documents in the trash to restore or to delete for good."""

    file_ids: list[Annotated[int, Field(gt=0, le=2**63 - 1)]] = Field(min_length=1, max_length=500)


class TrashDeletion(TrashSelection):
    """Documents to delete for good; ``with_original`` also removes what would stay as proof for others (#2083)."""

    with_original: StrictBool = False


def _own_trash(request: Request, db: Session, *, kept: bool = False) -> OrmQuery:
    """The signed-in user's trashed documents; Tribe members never see each other's trash.

    With *kept* instead the originals that stay as proof for letters made from a deleted stack (#2083).
    """
    query = trash.trashed_only(db.query(FileRecord))
    query = apply_owner_filter(query, request)
    if settings.multi_user_enabled:
        query = query.filter(FileRecord.owner_id == get_current_owner_id(request))
    return query.filter(FileRecord.kept_as_proof_at.isnot(None) if kept else FileRecord.kept_as_proof_at.is_(None))


class CopySelection(BaseModel):
    """Documents a person is about to delete."""

    file_ids: list[Annotated[int, Field(gt=0, le=2**63 - 1)]] = Field(min_length=1, max_length=5000)


@router.post("/files/copies")
@require_login
def list_copies(request: Request, body: CopySelection, db: DbSession) -> dict[str, Any]:
    """Tell where the signed-in user's documents were filed, for the question "delete the copies too?".

    ``places`` are storages the copies can be deleted from, ``staying`` storages where they stay in any case.
    ``others`` says that somebody else received a copy, which stays theirs. ``proof_for`` counts the other documents
    for which the received file stays as proof.
    """
    owner_id = get_current_owner_id(request)
    query = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id.in_(set(body.file_ids)))
    records = [r for r in query if get_file_role(r, owner_id, db) == "owner"]
    found = trashed_copies.find_places(db, records)
    relying = set().union(*documents_relying_on(db, [int(r.id) for r in records]).values())
    return {
        "places": found.names,
        "staying": found.staying,
        "others": found.others,
        "proof_for": len(relying - set(body.file_ids)),
    }


def _trash_title(record: FileRecord) -> str | None:
    try:
        metadata = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return None
    title = metadata.get("title") if isinstance(metadata, dict) else None
    return str(title) if title else None


def _trash_selection(
    request: Request, db: Session, file_ids: list[int], *, with_kept: bool = False
) -> list[FileRecord]:
    records = _own_trash(request, db).filter(FileRecord.id.in_(set(file_ids))).all()
    if with_kept:
        records += _own_trash(request, db, kept=True).filter(FileRecord.id.in_(set(file_ids))).all()
    if len(records) != len(set(file_ids)):
        raise HTTPException(status_code=404, detail="Some documents are not in your trash")
    return records


@router.get("/trash")
@require_login
def list_trash(request: Request, db: DbSession) -> dict[str, Any]:
    """List the signed-in user's documents in the trash, newest first.

    ``kept`` lists the originals of deleted stacks that stay as proof for the letters made from them.
    """
    records = _own_trash(request, db).order_by(FileRecord.deleted_at.desc(), FileRecord.id.desc()).limit(500).all()
    copies = trashed_copies.copies_in_trash(db, records)
    kept = _own_trash(request, db, kept=True).order_by(FileRecord.kept_as_proof_at.desc()).limit(500).all()
    sources = {int(r.id): r.original_file_path for r in kept}
    stamps = db.query(ArrivalStamp.file_id, ArrivalStamp.source_path).filter(ArrivalStamp.file_id.in_(sources))
    stamped = {int(file_id) for file_id, source in stamps if sources[int(file_id)] == source}
    relying = documents_relying_on(db, [int(r.id) for r in records])
    letters = letters_from(db, [int(r.id) for r in kept])
    return {
        "retention_days": trash.retention_days(),
        "items": [
            {
                "id": r.id,
                "filename": r.original_filename,
                "title": _trash_title(r),
                "deleted_at": r.deleted_at.isoformat() if r.deleted_at else None,
                "purge_after": (p.isoformat() if (p := trash.purge_after(r)) else None),
                "proof_for": len(relying.get(int(r.id), ())),
                **copies[int(r.id)],
            }
            for r in records
        ],
        "kept": [
            {
                "id": r.id,
                "filename": r.original_filename,
                "received_at": r.created_at.isoformat() if r.created_at else None,
                "letters": len(letters.get(int(r.id), ())),
                "stamped": int(r.id) in stamped,
            }
            for r in kept
        ],
    }


@router.get("/trash/{file_id}/original")
@require_login
def download_kept_original(
    request: Request,
    file_id: int,
    db: DbSession,
    stamped: bool = Query(False, description="Together with its time stamp in one ASiC-S container"),
) -> Response:
    """Download the received file of a deleted stack that stays as proof for its letters; only for its owner."""
    from fastapi.responses import FileResponse

    record = _own_trash(request, db, kept=True).filter(FileRecord.id == file_id).first()
    path = stored_original(record, Path(settings.workdir).resolve()) if record else None
    if record is None or path is None:
        raise HTTPException(status_code=404, detail="No kept original with this id")
    if stamped:
        return _stamped_original(request, db, record)
    return FileResponse(
        path=path,
        media_type="application/octet-stream",
        filename=sanitize_filename(record.original_filename or path.name),
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/trash/restore")
@require_login
def restore_from_trash(request: Request, body: TrashSelection, db: DbSession) -> dict[str, Any]:
    """Take documents out of the trash."""
    records = _trash_selection(request, db, body.file_ids)
    restored = trash.restore(db, records)
    invalidate_attention_counts(get_current_owner_id(request))
    for record in records:
        queue_property_index(record.owner_id, property_memberships(db, record.id))
    record_change(
        db,
        request,
        action="document.restore",
        resource_type="document",
        details={"count": len(restored), "ids": restored},
    )
    return {"status": "success", "restored_ids": restored}


@router.post("/trash/copies")
@require_login
def delete_copies_of_trashed(request: Request, body: TrashSelection, db: DbSession) -> dict[str, Any]:
    """Delete the copies of trashed documents at the storages, or try again where that failed."""
    if not settings.allow_file_delete:
        raise HTTPException(status_code=403, detail="File deletion is disabled in the configuration")
    records = _trash_selection(request, db, body.file_ids)
    if any(r.legal_hold for r in records):
        raise HTTPException(status_code=409, detail="Files under legal hold cannot be deleted")
    queued = trashed_copies.request_removal(db, records)
    db.commit()
    trashed_copies.queue(queued)
    record_change(
        db,
        request,
        action="document.trash_copies",
        resource_type="document",
        details={"count": len(queued), "ids": queued},
    )
    return {"status": "success", "queued_ids": queued}


@router.post("/trash/delete")
@require_login
def delete_from_trash(request: Request, body: TrashDeletion, db: DbSession) -> dict[str, Any]:
    """Delete documents in the trash for good, without waiting for the purge.

    The received file of a stack stays as proof while letters made from it exist, unless ``with_original`` is set.
    """
    if not settings.allow_file_delete:
        raise HTTPException(status_code=403, detail="File deletion is disabled in the configuration")
    records = _trash_selection(request, db, body.file_ids, with_kept=body.with_original)
    if any(r.legal_hold for r in records):
        raise HTTPException(status_code=409, detail="Files under legal hold cannot be deleted")
    if trashed_copies.pending(db, [int(r.id) for r in records]):
        raise HTTPException(status_code=409, detail="The copies at the storages are still being deleted")
    deleted = trash.delete_permanently(db, records, with_original=body.with_original)
    record_change(
        db,
        request,
        action="document.delete",
        resource_type="document",
        details={"count": len(deleted), "ids": deleted, "with_original": body.with_original},
    )
    if len(deleted) != len(records):
        raise HTTPException(
            status_code=500, detail="Some files could not be removed; their documents stay in the trash"
        )
    return {"status": "success", "deleted_ids": deleted}


@router.delete("/files/{file_id}")
@require_login
def delete_file_record(request: Request, file_id: int, db: DbSession, copies: bool = False):
    """
    Move a document to the trash (#1706), with ``copies=true`` also its copies at the owner's storages.

    It can be restored for ``TRASH_RETENTION_DAYS``; the daily purge then removes the database entry for good.
    Only the file owner may delete a document. Administrative status never overrides owner control.
    """
    # Check if file deletion is allowed
    if not settings.allow_file_delete:
        raise HTTPException(status_code=403, detail="File deletion is disabled in the configuration")

    try:
        # Find the file record, scoped to the current user in multi-user mode
        query = db.query(FileRecord).filter(FileRecord.id == file_id)
        query = apply_owner_filter(query, request)
        file_record = query.first()

        if not file_record:
            raise HTTPException(status_code=404, detail=f"File record with ID {file_id} not found")
        if file_record.legal_hold:
            raise HTTPException(status_code=409, detail="File is under legal hold and cannot be deleted")

        owner_id = get_current_owner_id(request)
        role = get_file_role(file_record, owner_id, db)
        if role != "owner":
            raise HTTPException(
                status_code=403,
                detail="Only the file owner can delete this document",
            )

        logger.info("Moving file record %s to the trash", file_id)
        property_years = property_memberships(db, file_id)
        record_owner = file_record.owner_id
        queued = trashed_copies.request_removal(db, [file_record]) if copies else []
        trash.move_to_trash(db, [file_record], owner_id)
        trashed_copies.queue(queued, wait=trashed_copies.UNDO_SECONDS)
        invalidate_attention_counts(owner_id)
        discard_delivery_copies(file_id)
        queue_property_index(record_owner, property_years)  # the property year file loses it (#1621)
        record_change(
            db,
            request,
            action="document.trash",
            resource_type="document",
            resource_id=file_id,
            details={"copies": copies},
        )

        return {
            "status": "success",
            "message": f"File record {file_id} moved to the trash",
            "trashed_ids": [file_id],
            "retention_days": trash.retention_days(),
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.exception(f"Error deleting file record {file_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error deleting file record: {str(e)}")


@router.post("/files/bulk-delete")
@require_login
def bulk_delete_files(request: Request, file_ids: List[int], db: DbSession, copies: bool = False):
    """
    Move several documents to the trash, with ``copies=true`` also their copies at the owner's storages.
    Only the file owner may delete each document.
    """
    # Check if file deletion is allowed
    if not settings.allow_file_delete:
        raise HTTPException(status_code=403, detail="File deletion is disabled in the configuration")

    try:
        # Find all file records
        query = db.query(FileRecord).filter(FileRecord.id.in_(file_ids))
        query = apply_owner_filter(query, request)
        file_records = query.all()

        if not file_records or len(file_records) != len(set(file_ids)):
            raise HTTPException(status_code=404, detail="No files found with the provided IDs")
        held_ids = [f.id for f in file_records if f.legal_hold]
        if held_ids:
            raise HTTPException(
                status_code=409,
                detail=f"Files under legal hold cannot be deleted. File IDs: {held_ids}",
            )

        owner_id = get_current_owner_id(request)
        non_owner_ids = [f.id for f in file_records if get_file_role(f, owner_id, db) != "owner"]
        if non_owner_ids:
            raise HTTPException(
                status_code=403,
                detail=f"You can only delete files you own. Not owner of file IDs: {non_owner_ids}",
            )

        deleted_count = len(file_records)
        deleted_ids = [f.id for f in file_records]
        operation = _record_bulk_operation(
            db,
            request,
            "delete",
            deleted_count,
            state="completed",
            completed_items=deleted_count,
            result={"deleted_ids": deleted_ids},
        )

        logger.info("Moving %d file records to the trash: IDs=%s", deleted_count, deleted_ids)

        property_years: dict[str, set[tuple[str, int]]] = {}
        for record in file_records:
            property_years.setdefault(str(record.owner_id or ""), set()).update(property_memberships(db, record.id))

        queued = trashed_copies.request_removal(db, file_records) if copies else []
        trash.move_to_trash(db, file_records, owner_id)
        trashed_copies.queue(queued, wait=trashed_copies.UNDO_SECONDS)
        invalidate_attention_counts(owner_id)
        for deleted_id in deleted_ids:
            discard_delivery_copies(deleted_id)
        for record_owner, years in property_years.items():
            queue_property_index(record_owner, years)  # the property year files lose them (#1621)
        record_change(
            db,
            request,
            action="document.trash",
            resource_type="document",
            details={"count": deleted_count, "ids": deleted_ids, "copies": copies},
        )

        return {
            "status": "success",
            "message": f"Moved {deleted_count} file records to the trash",
            "deleted_ids": deleted_ids,
            "trashed_ids": deleted_ids,
            "retention_days": trash.retention_days(),
            "bulk_action": _bulk_action_status("delete", deleted_count, deleted_ids, operation.id),
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.exception(f"Error bulk deleting file records: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error bulk deleting file records: {str(e)}")


class ReprocessRequest(BaseModel):
    quality_level: str | None = None
    #: Turn the text or web page that hides under the name of a PDF into a real one.
    convert_content: StrictBool = False


class BulkReprocessRequest(BaseModel):
    file_ids: List[int]
    step_up: StrictBool = False


def _queue_reprocessing(
    db: Session,
    record: FileRecord,
    path: str,
    level: str | None,
    *,
    bulk: bool = False,
    work_list: bool = False,
    convert_content: bool = False,
) -> Any:
    """Commit the click before dispatch so even a fast worker can verify the exact level."""
    previous = record.ai_quality_level
    kwargs: dict[str, Any] = {"file_id": record.id}
    # A retry with an own key must not authorize an instance upgrade if the key disappears while queued.
    if level is not None and len(levels()) > 1:
        kwargs["quality_level"] = level
    if convert_content:
        kwargs["convert_content"] = True
    changed = level is not None and previous != level
    if changed:
        record.ai_quality_level = level
        db.commit()
    try:
        if not bulk:
            return process_document.delay(path, original_filename=record.original_filename, **kwargs)
        if work_list:
            account = hashlib.sha256(str(record.owner_id or "single-user").encode(), usedforsecurity=False).hexdigest()
            return process_document.apply_async(
                args=(path,), kwargs=kwargs, priority=9, headers={"bulk_upload": True, "work_list_owner": account}
            )
        # Legacy array requests still use delay. Mark their publication as low priority too.
        token = bulk_reprocess.set(True)
        try:
            return process_document.delay(path, **kwargs)
        finally:
            bulk_reprocess.reset(token)
    except Exception:
        if changed:
            db.refresh(record, with_for_update=True)
            if record.ai_quality_level == level:
                record.ai_quality_level = previous
                db.commit()
        raise


@router.post("/files/bulk-reprocess")
@require_login
def bulk_reprocess_files(request: Request, file_ids: List[int] | BulkReprocessRequest, db: DbSession):
    """
    Reprocess multiple files by queuing them for processing.
    """
    try:
        structured = isinstance(file_ids, BulkReprocessRequest)
        step_up = False
        if isinstance(file_ids, BulkReprocessRequest):
            step_up = file_ids.step_up
            file_ids = file_ids.file_ids
        query = db.query(FileRecord).filter(FileRecord.id.in_(file_ids))
        query = apply_owner_filter(query, request)
        file_records = query.order_by(FileRecord.id).all()

        owner_id = get_current_owner_id(request)
        if (
            not file_records
            or len(file_records) != len(set(file_ids))
            or any(
                not has_file_role(record, owner_id, db, minimum_role=FILE_SHARE_ROLE_EDITOR) for record in file_records
            )
        ):
            raise HTTPException(status_code=404, detail="No files found with the provided IDs")

        choices = quality_info(db, file_records)
        if not all(info["ai_allowed"] for info in choices.values()):
            raise HTTPException(status_code=409, detail=translate("ai_quality.disabled", _metadata_locale(request)))
        at_top = []
        work_list = structured or request.headers.get("X-DocuElevate-Work-List") == "1"
        task_ids = []
        processed_files = []
        errors = []

        for record_id in choices:
            try:
                # A previous dispatch can commit or roll back. Verify the current row under a new lock.
                file_record = _editable_file(request, record_id, db)
                info = quality_info(db, [file_record])[record_id]
                if not info["ai_allowed"]:
                    raise HTTPException(
                        status_code=409, detail=translate("ai_quality.disabled", _metadata_locale(request))
                    )
                source_file = _reprocess_source_path(file_record)
                if not source_file:
                    errors.append(
                        {
                            "file_id": file_record.id,
                            "filename": file_record.original_filename,
                            "error": "Local file not found (original is missing too)",
                        }
                    )
                    continue

                level = None if info["uses_own_key"] else info["quality_level"]
                if step_up and info["next_quality_level"]:
                    level = info["next_quality_level"]
                task = _queue_reprocessing(db, file_record, source_file, level, bulk=True, work_list=work_list)
                if step_up and not info["next_quality_level"] and not info["uses_own_key"]:
                    at_top.append(file_record.id)
                task_ids.append(task.id)
                processed_files.append(
                    {
                        "file_id": file_record.id,
                        "filename": file_record.original_filename,
                        "task_id": task.id,
                    }
                )

                logger.info(
                    f"Reprocessing file: ID={file_record.id}, "
                    f"Filename={file_record.original_filename}, TaskID={task.id}"
                )

            except Exception as e:
                db.rollback()
                logger.error("Error reprocessing file %s (%s)", record_id, type(e).__name__)
                errors.append(
                    {
                        "file_id": record_id,
                        "error": e.detail
                        if isinstance(e, HTTPException)
                        else translate("ai_quality.queue_error", _metadata_locale(request)),
                    }
                )

        operation = _record_bulk_operation(
            db,
            request,
            "reprocess",
            len(file_records),
            state="queued" if task_ids else "completed",
            completed_items=0,
            failed_items=len(errors),
            task_ids=task_ids,
            result={"processed_files": processed_files, "errors": errors},
        )
        db.commit()
        if processed_files:
            invalidate_attention_counts(get_current_owner_id(request))

        return {
            "status": "success" if processed_files else "error",
            "message": f"Successfully queued {len(processed_files)} files for reprocessing",
            "at_top": at_top,
            "processed_files": processed_files,
            "errors": errors,
            "task_ids": task_ids,
            "bulk_action": {
                **_serialize_bulk_operation(operation),
                "updated_count": len(processed_files),
                "updated_ids": [item["file_id"] for item in processed_files],
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error bulk reprocessing files (%s)", type(e).__name__)
        raise HTTPException(
            status_code=500, detail=translate("ai_quality.bulk_error", _metadata_locale(request))
        ) from e


@router.post("/files/bulk-reprocess-cloud-ocr")
@require_login
def bulk_reprocess_files_cloud_ocr(request: Request, file_ids: List[int], db: DbSession):
    """
    Reprocess multiple files with forced Cloud OCR (Azure Document Intelligence).

    Useful for re-running OCR on files with poor text quality or missing OCR text.
    """
    try:
        query = db.query(FileRecord).filter(FileRecord.id.in_(file_ids))
        query = apply_owner_filter(query, request)
        file_records = query.all()

        if not file_records:
            raise HTTPException(status_code=404, detail="No files found with the provided IDs")

        task_ids = []
        processed_files = []
        errors = []

        for file_record in file_records:
            try:
                source_file = None
                for path in [file_record.original_file_path, file_record.local_filename]:
                    if path and os.path.exists(path):
                        source_file = path
                        break

                if not source_file:
                    errors.append(
                        {
                            "file_id": file_record.id,
                            "filename": file_record.original_filename,
                            "error": "File not found on disk",
                        }
                    )
                    continue

                task = process_document.delay(
                    source_file,
                    original_filename=file_record.original_filename,
                    file_id=file_record.id,
                    force_cloud_ocr=True,
                )
                task_ids.append(task.id)
                processed_files.append(
                    {
                        "file_id": file_record.id,
                        "filename": file_record.original_filename,
                        "task_id": task.id,
                    }
                )
                logger.info(
                    f"Bulk Cloud OCR reprocessing: ID={file_record.id}, "
                    f"Filename={file_record.original_filename}, TaskID={task.id}"
                )
            except Exception as e:
                logger.exception(f"Error queuing Cloud OCR for file {file_record.id}: {str(e)}")
                errors.append(
                    {
                        "file_id": file_record.id,
                        "filename": file_record.original_filename,
                        "error": str(e),
                    }
                )

        return {
            "status": "success" if processed_files else "error",
            "message": f"Successfully queued {len(processed_files)} files for Cloud OCR reprocessing",
            "processed_files": processed_files,
            "errors": errors,
            "task_ids": task_ids,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error bulk reprocessing files with Cloud OCR: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error bulk reprocessing files with Cloud OCR: {str(e)}")


@router.post("/files/bulk-assign-pipeline")
@require_login
def bulk_assign_pipeline_to_files(request: Request, body: BulkPipelineAssignment, db: DbSession):
    """Assign or clear a processing pipeline for multiple files."""
    from app.auth import get_current_user, get_current_user_id
    from app.models import Pipeline

    try:
        user = get_current_user(request)
        user_id = get_current_user_id(request)
        owner_id = get_current_owner_id(request)
        is_admin = bool(user and user.get("is_admin"))

        query = db.query(FileRecord).filter(FileRecord.id.in_(body.file_ids))
        query = apply_owner_filter(query, request)
        file_records = query.all()
        if not file_records:
            raise HTTPException(status_code=404, detail="No files found with the provided IDs")

        if not is_admin:
            non_owner_ids = [f.id for f in file_records if f.owner_id != owner_id]
            if non_owner_ids:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only route files you own. Not owner of file IDs: {non_owner_ids}",
                )

        if body.pipeline_id is not None:
            pipeline = db.query(Pipeline).filter(Pipeline.id == body.pipeline_id).first()
            if not pipeline:
                raise HTTPException(status_code=404, detail="Pipeline not found")
            if not is_admin and pipeline.owner_id is not None and pipeline.owner_id != user_id:
                raise HTTPException(status_code=404, detail="Pipeline not found")

        updated_ids = [file_record.id for file_record in file_records]
        operation = _record_bulk_operation(
            db,
            request,
            "route",
            len(updated_ids),
            state="completed",
            completed_items=len(updated_ids),
            result={"updated_ids": updated_ids, "pipeline_id": body.pipeline_id},
        )
        for file_record in file_records:
            file_record.pipeline_id = body.pipeline_id
            file_record.pipeline_routing_rule_id = None
            if body.pipeline_id is None:
                file_record.pipeline_assignment_source = "default"
                file_record.pipeline_assignment_reason = "Bulk route cleared; using the owner or system default profile"
            else:
                file_record.pipeline_assignment_source = "bulk_route"
                file_record.pipeline_assignment_reason = "Processing profile assigned from bulk search results"

        db.commit()

        logger.info("Bulk pipeline assignment updated %d files to pipeline=%r", len(updated_ids), body.pipeline_id)
        return {
            "status": "success",
            "message": f"Updated routing for {len(updated_ids)} selected document(s)",
            "bulk_action": _bulk_action_status("route", len(updated_ids), updated_ids, operation.id),
            "updated_count": len(updated_ids),
            "updated_ids": updated_ids,
            "pipeline_id": body.pipeline_id,
        }
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.exception(f"Error bulk assigning pipeline: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error bulk assigning pipeline: {str(e)}")


@router.post("/files/bulk-tag")
@require_login
def bulk_tag_files(request: Request, body: BulkTagRequest, db: DbSession):
    """Add or replace tags for multiple files."""
    from app.auth import get_current_user

    try:
        tags = _normalize_tags(body.tags)
        user = get_current_user(request)
        owner_id = get_current_owner_id(request)
        is_admin = bool(user and user.get("is_admin"))

        query = db.query(FileRecord).filter(FileRecord.id.in_(body.file_ids))
        query = apply_owner_filter(query, request)
        file_records = query.all()
        if not file_records:
            raise HTTPException(status_code=404, detail="No files found with the provided IDs")

        if not is_admin:
            non_owner_ids = [f.id for f in file_records if f.owner_id != owner_id]
            if non_owner_ids:
                raise HTTPException(
                    status_code=403,
                    detail=f"You can only tag files you own. Not owner of file IDs: {non_owner_ids}",
                )

        updated_ids = [file_record.id for file_record in file_records]
        operation = _record_bulk_operation(
            db,
            request,
            "tag",
            len(updated_ids),
            state="completed",
            completed_items=len(updated_ids),
            result={"updated_ids": updated_ids, "tags": tags, "mode": body.mode},
        )
        for file_record in file_records:
            metadata = _metadata_with_tags(file_record, tags, body.mode)
            file_record.ai_metadata = json.dumps(metadata, ensure_ascii=False)

        db.commit()

        try:
            from app.utils.webhook import dispatch_webhook_event

            for file_record in file_records:
                dispatch_webhook_event(
                    "document.metadata_updated",
                    {
                        "file_id": file_record.id,
                        "filename": file_record.original_filename,
                        "updated_fields": ["tags"],
                        "mode": body.mode,
                        "owner_id": file_record.owner_id,
                    },
                )
        except Exception as webhook_exc:
            logger.warning("Failed to dispatch document.metadata_updated webhook after bulk tag: %s", webhook_exc)

        logger.info("Bulk tag updated %d files using mode=%s tags=%s", len(updated_ids), body.mode, tags)
        return {
            "status": "success",
            "message": f"Updated tags for {len(updated_ids)} selected document(s)",
            "bulk_action": _bulk_action_status("tag", len(updated_ids), updated_ids, operation.id),
            "updated_count": len(updated_ids),
            "updated_ids": updated_ids,
            "tags": tags,
            "mode": body.mode,
        }
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.exception(f"Error bulk tagging files: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error bulk tagging files: {str(e)}")


MAX_REDELIVER_FILES = 5000
REDELIVER_PENDING_MIN_AGE_MINUTES = 60


class SkipDeliveryRequest(BaseModel):
    """Skip one explicit upload destination on the selected documents only."""

    model_config = ConfigDict(extra="forbid", strict=True)
    file_ids: list[PositiveInt] = Field(min_length=1, max_length=500)
    destination: str = Field(max_length=100, pattern=r"^upload_to_[a-zA-Z0-9_]+$")


@router.post("/files/skip-delivery")
@require_login
def skip_delivery(request: Request, body: SkipDeliveryRequest, db: DbSession) -> dict[str, list[int]]:
    """Acknowledge failed uploads without changing other steps or scheduling work."""
    owner = get_current_owner_id(request)
    ids = sorted(set(body.file_ids))
    missing = HTTPException(status_code=404, detail=translate("delivery.not_found", _metadata_locale(request)))
    if ids[-1] > 2**63 - 1:
        # A JSON integer can exceed the range accepted by the database driver.
        raise missing
    records = (
        own_files(db.query(FileRecord), request, owner)
        .options(
            load_only(
                FileRecord.id, FileRecord.owner_id, FileRecord.tenant_id, FileRecord.tribe_id, FileRecord.is_private
            )
        )
        .filter(FileRecord.id.in_(ids))
        .order_by(FileRecord.id)
        .with_for_update()
        .all()
    )
    if len(records) != len(ids) or any(
        not has_file_role(record, owner, db, minimum_role=FILE_SHARE_ROLE_EDITOR) for record in records
    ):
        raise missing
    target = db.query(FileProcessingStep).filter(
        FileProcessingStep.file_id.in_(ids), FileProcessingStep.step_name == body.destination
    )
    steps = target.order_by(FileProcessingStep.file_id).with_for_update().all()
    if len(steps) != len(ids):
        raise missing
    changed = [step.file_id for step in steps if step.status == "failure"]
    if changed:
        now = datetime.now(timezone.utc)
        message = translate(
            "delivery_list.skipped_by", owner=owner or translate("delivery_list.local_user"), date=now.date()
        )
        updated = target.filter(FileProcessingStep.status == "failure", FileProcessingStep.file_id.in_(changed)).update(
            {"status": "skipped", "error_message": message, "completed_at": now, "delivery_override": None},
            synchronize_session=False,
        )
        if updated != len(changed):
            db.rollback()
            raise HTTPException(status_code=409, detail=translate("delivery.busy", _metadata_locale(request)))
        close_delivery_questions(db, changed, owner)
        db.commit()
        invalidate_attention_counts(owner)
    return {"skipped_ids": changed}


class BulkRedeliverRequest(BaseModel):
    """Select which failed destination deliveries to send again."""

    file_ids: list[int] | None = Field(default=None, description="Files to redeliver; omit to use the filters")
    destination: str | None = Field(
        default=None,
        max_length=120,
        description="Only this upload step, e.g. 'upload_to_dropbox' or 'upload_to_user_integration_7'",
    )
    since: datetime | None = Field(default=None, description="Only files uploaded at or after this time")
    until: datetime | None = Field(default=None, description="Only files uploaded before this time")
    include_pending: bool = Field(
        default=False,
        description=f"Also resend uploads stuck in 'pending' for more than {REDELIVER_PENDING_MIN_AGE_MINUTES} minutes",
    )


@router.post("/files/bulk-redeliver")
@require_login
def bulk_redeliver_files(request: Request, body: BulkRedeliverRequest, db: DbSession):
    """Send failed destination uploads again without running OCR, AI extraction or embedding.

    Uses the already processed file. Only upload steps in state ``failure``
    (and, with ``include_pending``, long-stuck ``pending``) are queued. Each
    queued step is set back to ``pending``, so running the action twice does
    not queue the same delivery twice.
    """
    from datetime import timedelta

    if not body.file_ids and body.since is None and body.until is None and not body.destination:
        raise HTTPException(status_code=400, detail="Select files or set at least one filter")
    if body.destination is not None and not body.destination.startswith("upload_to_"):
        raise HTTPException(status_code=400, detail="destination must be an upload step name (upload_to_...)")

    # Files replaced by a complete rescan (#1399) are not delivered again.
    files_query = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.superseded_by_id.is_(None))
    if body.file_ids:
        files_query = files_query.filter(FileRecord.id.in_(body.file_ids))
    if body.since is not None:
        files_query = files_query.filter(FileRecord.created_at >= body.since)
    if body.until is not None:
        files_query = files_query.filter(FileRecord.created_at < body.until)
    file_ids_subquery = files_query.with_entities(FileRecord.id).subquery()

    statuses = ["failure"]
    stale_before = datetime.now(timezone.utc) - timedelta(minutes=REDELIVER_PENDING_MIN_AGE_MINUTES)
    steps_query = db.query(FileProcessingStep).filter(
        FileProcessingStep.file_id.in_(db.query(file_ids_subquery.c.id)),
        FileProcessingStep.step_name.like("upload\\_to\\_%", escape="\\"),
    )
    if body.destination:
        steps_query = steps_query.filter(FileProcessingStep.step_name == body.destination)
    if body.include_pending:
        steps_query = steps_query.filter(
            or_(
                FileProcessingStep.status.in_(statuses),
                (FileProcessingStep.status == "pending") & (FileProcessingStep.updated_at < stale_before),
            )
        )
    else:
        steps_query = steps_query.filter(FileProcessingStep.status.in_(statuses))
    steps = steps_query.order_by(FileProcessingStep.file_id, FileProcessingStep.step_name).all()

    affected_file_ids = sorted({step.file_id for step in steps})
    if len(affected_file_ids) > MAX_REDELIVER_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"{len(affected_file_ids)} files match; narrow the selection to at most {MAX_REDELIVER_FILES}",
        )
    records = {
        record.id: record
        for record in apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id.in_(affected_file_ids))
    }

    queued: list[dict] = []
    errors: list[dict] = []
    task_ids: list[str] = []
    actor = get_current_owner_id(request)
    for step in steps:
        record = records.get(step.file_id)
        if not record or not has_file_role(record, actor, db, minimum_role=FILE_SHARE_ROLE_EDITOR):
            continue
        # Claim only if the step is still eligible. Retain the row lock until
        # commit so another caller cannot enqueue the same delivery in parallel.
        previous = {
            "status": step.status,
            "error_message": step.error_message,
            "completed_at": step.completed_at,
            "updated_at": step.updated_at,
        }
        claimed = steps_query.filter(
            FileProcessingStep.id == step.id, FileProcessingStep.error_message == step.error_message
        ).update({"status": "pending", "error_message": None, "completed_at": None}, synchronize_session=False)
        if not claimed:
            continue
        try:
            if _notion_delivery_uncertain(step):
                raise HTTPException(status_code=409, detail=translate("delivery.notion_uncertain"))
            result = _queue_upload_retry(record, step.step_name, db, backlog=True)
        except Exception as exc:
            db.query(FileProcessingStep).filter_by(id=step.id, status="pending").update(
                previous, synchronize_session=False
            )
            errors.append(
                {
                    "file_id": record.id,
                    "filename": record.original_filename,
                    "destination": step.step_name,
                    "error": str(exc.detail) if isinstance(exc, HTTPException) else translate("delivery.queue_failed"),
                }
            )
            continue
        task_ids.append(result["task_id"])
        queued.append(
            {
                "file_id": record.id,
                "filename": record.original_filename,
                "destination": step.step_name,
                "task_id": result["task_id"],
            }
        )

    operation = _record_bulk_operation(
        db,
        request,
        "redeliver",
        len(steps),
        state="queued" if task_ids else "completed",
        failed_items=len(errors),
        task_ids=task_ids,
        result={"queued": queued, "errors": errors},
    )
    close_delivery_questions(db, sorted({one["file_id"] for one in queued}), actor)
    db.commit()
    if queued:
        invalidate_attention_counts(get_current_owner_id(request))
    logger.info("Bulk redelivery queued %d upload(s), %d error(s)", len(queued), len(errors))

    return {
        "status": "success" if queued or not errors else "error",
        "message": f"Queued {len(queued)} deliveries for {len({q['file_id'] for q in queued})} files",
        "queued": queued,
        "errors": errors,
        "task_ids": task_ids,
        "bulk_action": _serialize_bulk_operation(operation),
    }


@router.post("/files/bulk-download")
@require_login
def bulk_download_files(request: Request, file_ids: List[int], db: DbSession):
    """
    Download multiple files as a single ZIP archive.

    For each file, the processed version is preferred; falls back to the original.
    Files not found on disk are silently skipped.
    """
    try:
        query = db.query(FileRecord).filter(FileRecord.id.in_(file_ids))
        query = apply_owner_filter(query, request)
        file_records = query.all()

        if not file_records:
            raise HTTPException(status_code=404, detail="No files found with the provided IDs")

        zip_buffer = io.BytesIO()
        added = 0
        seen_names: dict[str, int] = {}

        with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            workdir = settings.workdir
            processed_dir = os.path.join(workdir, "processed")

            for file_record in file_records:
                # Resolve file path: processed first, then original/local
                base_filename = os.path.splitext(file_record.original_filename or "file")[0]
                candidate_paths = [
                    file_record.processed_file_path,
                    file_record.original_file_path,
                    file_record.local_filename,
                    os.path.join(processed_dir, f"{file_record.filehash}.pdf"),
                    os.path.join(processed_dir, f"{base_filename}_processed.pdf"),
                ]

                file_path = None
                for path in candidate_paths:
                    if path and os.path.exists(path):
                        file_path = path
                        break

                if not file_path:
                    logger.warning(f"Skipping file {file_record.id}: no file found on disk")
                    continue

                # Build a unique archive name to avoid collisions
                archive_name = file_record.original_filename or os.path.basename(file_path)
                archive_name = sanitize_filename(archive_name)
                if archive_name in seen_names:
                    seen_names[archive_name] += 1
                    stem, ext = os.path.splitext(archive_name)
                    archive_name = f"{stem}_{seen_names[archive_name]}{ext}"
                else:
                    seen_names[archive_name] = 0

                zf.write(file_path, archive_name)
                added += 1

        if added == 0:
            raise HTTPException(status_code=404, detail="None of the selected files could be found on disk")

        zip_buffer.seek(0)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        zip_filename = f"docuelevate_bulk_{timestamp}.zip"

        logger.info(f"Bulk download: packed {added} file(s) into {zip_filename}")

        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{zip_filename}"'},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error creating bulk download ZIP: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error creating bulk download ZIP: {str(e)}")


def _metadata_locale(request: Request) -> str:
    """Use only canonical language catalog entries when selecting a translation file."""
    language = get_language_info(detect_language(request))
    return language["code"] if language else DEFAULT_LANGUAGE


def _editable_file(request: Request, file_id: int, db: Session) -> FileRecord:
    record = (
        apply_owner_filter(db.query(FileRecord), request)
        .filter_by(id=file_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not record or not has_file_role(record, get_current_owner_id(request), db, minimum_role=FILE_SHARE_ROLE_EDITOR):
        raise HTTPException(status_code=404, detail=translate("metadata.not_found", _metadata_locale(request)))
    return record


@router.patch("/files/{file_id}/metadata")
@require_login
async def patch_file_metadata(request: Request, file_id: int, body: MetadataPatch, db: DbSession) -> dict[str, Any]:
    """Save manual corrections and close pending reviews without running the pipeline."""
    record = _editable_file(request, file_id, db)
    now = datetime.now(timezone.utc)
    reviewer = get_current_owner_id(request)
    review_owner = record.owner_id if settings.multi_user_enabled else reviewer
    pending = db.query(DocumentReviewItem).filter_by(file_id=file_id, status="pending").all()
    for item in pending:
        item.status = "resolved"
        item.resolved_at = now
        item.resolved_by = reviewer
        item.resolution_note = "edited by hand"
    delivered = (
        db.query(FileProcessingStep.id)
        .filter_by(file_id=file_id, status="success")
        .filter(FileProcessingStep.step_name.startswith("upload_to_", autoescape=True))
        .first()
    )
    if body.bereich and body.bereich not in [*topics_for_file(db, record), FALLBACK_TOPIC]:
        raise HTTPException(status_code=422, detail=translate("metadata.invalid", _metadata_locale(request)))
    before = await run_in_threadpool(property_memberships, db, file_id)
    previous = stored_metadata(record)
    metadata = await run_in_threadpool(apply_metadata_patch, record, body, now)
    record_corrections(db, record, previous, body.model_dump(exclude_unset=True), record.owner_id or reviewer)
    if body.betrag is not None and (fact := only_payment(db, file_id)):
        # The letter and "what is coming up" show the same amount.
        money = parse_money(body.betrag)
        fact.amount_cents, fact.currency = money if money else (None, None)
        fact.source = "user"
        invalidate_upcoming_counts(record.owner_id)
    if pending:
        # The details were just corrected, so nobody has to be asked about them any more.
        close_for_file(db, KIND_REVIEW, file_id, actor=reviewer, channel="web")
    db.commit()
    await run_in_threadpool(queue_sidecar_refresh, file_id, db)
    # A reassigned document leaves its old property year file (#1621); the new one is refreshed with it.
    changed = before ^ await run_in_threadpool(property_memberships, db, file_id)
    await run_in_threadpool(queue_property_index, record.owner_id, changed)
    if pending:
        await run_in_threadpool(invalidate_attention_counts, review_owner)
    return {"metadata": text_repair.public_metadata(metadata), "refile_available": delivered is not None}


@router.post("/files/{file_id}/refile")
@require_login
async def refile_document(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Embed stored metadata and deliver the PDF without running OCR or AI again."""
    record = _editable_file(request, file_id, db)
    return await run_in_threadpool(
        _retry_pipeline_step, record, "embed_metadata_into_pdf", db, refile=True, locale=_metadata_locale(request)
    )


_UNLOCK_LIMIT = RateLimitItemPerMinute(100, 5)
_UNLOCK_BATCH_SIZE = 200


class UnlockPassword(BaseModel):
    """Keep passwords out of request representations and validation diagnostics."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    password: SecretStr | None = Field(default=None, min_length=1, max_length=256)
    save_as: str | None = Field(default=None, min_length=1, max_length=120, repr=False)
    password_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    try_saved: bool = False
    guess: bool = False
    _remembered: bool = PrivateAttr(default=False)


class UnlockBatch(UnlockPassword):
    """Omit the selection to use the signed-in user's password group."""

    file_ids: list[Annotated[int, Field(gt=0, le=2**63 - 1)]] | None = Field(
        default=None, max_length=_UNLOCK_BATCH_SIZE
    )


def _unlock_schema(model: type[UnlockPassword]) -> dict[str, Any]:
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": model.model_json_schema()}}}}


@require_login
async def _read_unlock_body(request: Request) -> UnlockPassword:
    # FastAPI normally echoes invalid input (including nested objects) in 422
    # responses. Validate here and never return the raw Pydantic errors.
    model = UnlockPassword if "file_id" in request.path_params else UnlockBatch
    try:
        return model.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, translate("pdf_unlock.invalid_request", _metadata_locale(request))) from None


async def _unlock_body(request: Request) -> UnlockPassword:
    # require_login wraps sync functions in an async wrapper, so authenticate the
    # request dependency and keep both CPU-bound endpoints on the thread pool.
    # The decorator returns a response on denial instead of raising.
    body = await _read_unlock_body(request)
    if not isinstance(body, UnlockPassword) or (settings.auth_enabled and get_current_owner_id(request) is None):
        raise HTTPException(401, translate("pdf_unlock.sign_in", _metadata_locale(request)))
    if sum((body.password is not None, body.password_id is not None, body.try_saved, body.guess)) != 1 or (
        body.save_as is not None and body.password is None
    ):
        raise HTTPException(422, translate("pdf_passwords.invalid_choice", _metadata_locale(request)))
    if body.guess and not settings.pdf_password_guess_enabled:
        raise HTTPException(403, translate("pdf_unlock.guess_disabled", _metadata_locale(request)))
    return body


def _count_unlock_attempt(owner_id: str | None, locale: str) -> None:
    # All editors of the same account's files share this fixed window.
    # A single-user instance can contain legacy files with different owner IDs.
    account = owner_id if settings.multi_user_enabled and owner_id else SINGLE_USER_PRIVACY_OWNER
    key = ("pdf-unlock", account)
    try:
        limiter = _get_auth_limiter()
        if limiter.hit(_UNLOCK_LIMIT, *key):
            return
        reset = limiter.get_window_stats(_UNLOCK_LIMIT, *key).reset_time
    except Exception:
        raise HTTPException(503, translate("pdf_unlock.unavailable", locale)) from None
    raise HTTPException(
        429,
        translate("pdf_unlock.rate_limit", locale),
        headers={"Retry-After": str(max(1, math.ceil(reset - time.time())))},
    )


def _saved_deadline() -> float:
    # Disabling automatic checks does not disable a manual request. Use the
    # standard budget as a minimum, including for a very small automatic budget.
    return time.monotonic() + max(20.0, settings.pdf_password_auto_budget_seconds)


def _unlock_with_saved(
    request: Request,
    db: Session,
    record: FileRecord,
    body: UnlockPassword,
    source: Path,
    target: Path,
    locale: str,
    deadline: float,
) -> None:
    owner = current_vault_account_id(request)
    if body.password_id is not None:
        entry = owned_password(db, owner, body.password_id, locale)
        _count_unlock_attempt(record.owner_id, locale)
        try:
            password = read_saved_password(entry)
        except ValueError:
            raise HTTPException(409, translate("pdf_passwords.encryption_unavailable", locale)) from None
        unlock_pdf(str(source), password, str(target), stage_only=True)
    else:
        # Only the owner's existing credentials are eligible. Count this as
        # one manual attempt per file, with one shared deadline for the request.
        if time.monotonic() >= deadline:
            raise HTTPException(503, translate("pdf_passwords.timeout", locale))
        _count_unlock_attempt(record.owner_id, locale)
        entries = saved_passwords(db, owner)
        try:
            match = check_saved_for_request(source, target, entries, deadline)
        except PasswordUnavailableError:
            raise HTTPException(409, translate("pdf_passwords.encryption_unavailable", locale)) from None
        except TimeoutError:
            raise HTTPException(503, translate("pdf_passwords.timeout", locale)) from None
        if match is None:
            raise HTTPException(422, translate("pdf_passwords.no_match", locale))
        entry = match
    record_password_use(db, entry, record.id)


def _unlock_once(
    request: Request, db: Session, file_id: int, body: UnlockPassword, *, batch: bool, deadline: float
) -> str:
    record = _editable_file(request, file_id, db)
    locale = _metadata_locale(request)
    person = get_current_owner_id(request)
    # Shared editors can still type a one-off password. Never use a saved
    # credential on a different account's document or disclose its label there.
    owner_only = batch or body.password is None or body.save_as is not None
    if owner_only and settings.multi_user_enabled and record.owner_id != get_current_owner_id(request):
        raise HTTPException(404, translate("metadata.not_found", locale))
    if (record.original_file_path or "").endswith(UNLOCKED_SUFFIX):
        raise HTTPException(409, translate("pdf_unlock.already", locale))
    try:
        path = _reprocess_source_path(record)
        if not path:
            raise HTTPException(400, translate("pdf_unlock.missing", locale))
        source = Path(path)
        target = unlocked_target(source)
        if source.stat().st_size > settings.max_upload_size:
            raise HTTPException(413, translate("pdf_unlock.too_large", locale))
        with tempfile.TemporaryDirectory(dir=target.parent) as directory:
            staged = Path(directory) / "staged.pdf"
            if body.guess:
                cap = settings.pdf_password_guess_max_mb * 1024 * 1024
                if cap and source.stat().st_size > cap:
                    raise HTTPException(413, translate("pdf_unlock.too_large", locale))
                _count_unlock_attempt(record.owner_id, locale)
                # Each locked PDF gets its own hard budget, never shared across a batch.
                found = guess_for_request(
                    source,
                    staged,
                    bruteforce=settings.pdf_password_bruteforce_enabled,
                    deadline=time.monotonic() + settings.pdf_password_guess_budget_seconds,
                )
                if not found:
                    raise HTTPException(422, translate("pdf_unlock.guess_no_match", locale))
                return publish_staged_unlock(db, record, staged, target, batch=batch, asked_by=person)
            if body.password is None:
                _unlock_with_saved(request, db, record, body, source, staged, locale, deadline)
                return publish_staged_unlock(db, record, staged, target, batch=batch, asked_by=person)
            own = not settings.multi_user_enabled or record.owner_id == get_current_owner_id(request)
            owner = current_vault_account_id(request) if own else None
            auto_save = bool(owner and not body._remembered and auto_save_enabled(db, owner))
            if not owner or body._remembered or (not auto_save and body.save_as is None):
                _count_unlock_attempt(record.owner_id, locale)
                unlock_pdf(str(source), body.password.get_secret_value(), str(staged), stage_only=True)
                return publish_staged_unlock(db, record, staged, target, batch=batch, asked_by=person)
            with password_write_lock(db, owner):
                # Respect opt-out even if another tab changed the preference while waiting for the lock.
                auto_save = auto_save and auto_save_enabled(db, owner)
                pending = (
                    prepare_password(db, owner, body.save_as, body.password, locale)
                    if body.save_as is not None and not auto_save
                    else None
                )
                _count_unlock_attempt(record.owner_id, locale)
                unlock_pdf(str(source), body.password.get_secret_value(), str(staged), stage_only=True)
                if auto_save:
                    remember_verified_password(db, owner, record.id, body.password, locale, body.save_as)
                elif pending is not None:
                    db.add(pending)
                try:
                    task_id = publish_staged_unlock(db, record, staged, target, batch=batch, asked_by=person)
                except UnlockQueueError:
                    # The record and password already committed before publication.
                    body._remembered = True
                    raise
                # A batch creates its entry exactly once, on the first success.
                body._remembered = True
                return task_id
    except HTTPException:
        raise
    except WrongPdfPasswordError:
        raise HTTPException(422, translate("pdf_unlock.wrong", locale)) from None
    except PdfNotEncryptedError:
        raise HTTPException(409, translate("pdf_unlock.not_encrypted", locale)) from None
    except FileExistsError:
        raise HTTPException(409, translate("pdf_unlock.conflict", locale)) from None
    except UnlockQueueError:
        raise HTTPException(503, translate("pdf_unlock.queue_failed", locale)) from None
    except TimeoutError:
        raise HTTPException(503, translate("pdf_passwords.timeout", locale)) from None
    except ValueError:
        raise HTTPException(400, translate("pdf_unlock.unreadable", locale)) from None
    except Exception:
        raise HTTPException(500, translate("pdf_unlock.write_failed", locale)) from None


@router.post("/files/{file_id}/unlock", openapi_extra=_unlock_schema(UnlockPassword))
def unlock_file(
    request: Request, file_id: int, body: Annotated[UnlockPassword, Depends(_unlock_body)], db: DbSession
) -> dict[str, Any]:
    """Unlock and reprocess one editable PDF on the thread pool."""
    task_id = _unlock_once(request, db, file_id, body, batch=False, deadline=_saved_deadline())
    invalidate_attention_counts(get_current_owner_id(request))
    return {"status": "queued", "file_id": file_id, "task_id": task_id}


@router.post("/files/unlock-batch", openapi_extra=_unlock_schema(UnlockBatch))
def unlock_batch(request: Request, body: Annotated[UnlockBatch, Depends(_unlock_body)], db: DbSession) -> JSONResponse:
    """Try one password choice per file and queue successes at work-list priority."""
    if body.guess:
        # Guessing is slow per file; never loop it inside one synchronous request.
        raise HTTPException(422, translate("pdf_unlock.guess_single_only", _metadata_locale(request)))
    deadline = _saved_deadline()
    owner = get_current_owner_id(request)
    if body.file_ids is None:
        groups = build_failed_list(db, request, owner)["groups"]
        ids = next((group["file_ids"] for group in groups if group["cause"] == CAUSE_PASSWORD), [])[:_UNLOCK_BATCH_SIZE]
    else:
        ids = list(dict.fromkeys(body.file_ids))
        owned = own_files(db.query(FileRecord.id), request, owner)
        if owned.filter(FileRecord.id.in_(ids)).count() != len(ids):
            raise HTTPException(404, translate("metadata.not_found", _metadata_locale(request)))

    # Reject foreign IDs, duplicate labels and unavailable storage for the
    # whole request. Each write rechecks under the account lock before saving.
    if body.password_id is not None:
        owned_password(db, current_vault_account_id(request), body.password_id, _metadata_locale(request))
    if ids and body.save_as is not None and body.password is not None:
        prepare_password(db, current_vault_account_id(request), body.save_as, body.password, _metadata_locale(request))

    result: dict[str, Any] = {"unlocked": [], "wrong_password": [], "errors": []}
    for index, file_id in enumerate(ids):
        if body.try_saved and time.monotonic() >= deadline:
            message = translate("pdf_passwords.timeout", _metadata_locale(request))
            result["errors"].extend({"file_id": rest, "error": message} for rest in ids[index:])
            break
        try:
            _unlock_once(request, db, file_id, body, batch=True, deadline=deadline)
            result["unlocked"].append(file_id)
        except HTTPException as error:
            db.rollback()
            if error.status_code == 429:
                # Do not keep trying once the account's window is full. Report
                # completed work so the browser can remove just those rows.
                result["errors"].extend({"file_id": rest, "error": error.detail} for rest in ids[index:])
                if result["unlocked"]:
                    invalidate_attention_counts(owner)
                return JSONResponse({**result, "detail": error.detail}, status_code=429, headers=error.headers)
            if error.status_code == 422:
                result["wrong_password"].append(file_id)
            else:
                result["errors"].append({"file_id": file_id, "error": error.detail})
    if result["unlocked"]:
        invalidate_attention_counts(owner)
    return JSONResponse(result)


@router.post("/files/{file_id}/reprocess")
@require_login
def reprocess_single_file(request: Request, file_id: int, db: DbSession, body: ReprocessRequest | None = None):
    """
    Reprocess a single file by queuing it for processing again.

    Args:
        file_id: ID of the file to reprocess

    Returns:
        Task ID and status information
    """
    try:
        file_record = _editable_file(request, file_id, db)
        info = quality_info(db, [file_record])[file_id]
        locale = _metadata_locale(request)
        if not info["ai_allowed"]:
            raise HTTPException(status_code=409, detail=translate("ai_quality.disabled", locale))
        requested = body.quality_level if body else None
        level = info["quality_level"]
        if requested is not None:
            if requested not in levels():
                raise HTTPException(status_code=400, detail=translate("ai_quality.unknown_level", locale))
            if requested != level and requested != info["next_quality_level"]:
                raise HTTPException(status_code=400, detail=translate("ai_quality.one_step", locale))
            level = requested
        # Prefer the immutable original; the tmp working copy is removed after embedding.
        source_file = _reprocess_source_path(file_record)
        if not source_file:
            raise HTTPException(
                status_code=400,
                detail="File not found on disk (neither the original nor the local copy exists). Cannot reprocess.",
            )

        convert = body is not None and body.convert_content
        if convert and not conversion_extension(detect_content_type(source_file), requested=True):
            raise HTTPException(status_code=409, detail=translate("file_kind.not_convertible", locale))
        task = _queue_reprocessing(
            db, file_record, source_file, None if info["uses_own_key"] else level, convert_content=convert
        )
        invalidate_attention_counts(get_current_owner_id(request))

        logger.info(
            f"Reprocessing file: ID={file_record.id}, Filename={file_record.original_filename}, TaskID={task.id}"
        )

        return {
            "status": "success",
            "message": "File queued for reprocessing",
            "file_id": file_record.id,
            "filename": file_record.original_filename,
            "task_id": task.id,
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error("Error reprocessing file %s (%s)", file_id, type(e).__name__)
        raise HTTPException(
            status_code=500, detail=translate("ai_quality.queue_error", _metadata_locale(request))
        ) from e


@router.post("/files/{file_id}/reprocess-with-cloud-ocr")
@require_login
def reprocess_with_cloud_ocr(request: Request, file_id: int, db: DbSession):
    """
    Reprocess a single file with forced Cloud OCR processing.

    This endpoint forces Azure Document Intelligence OCR processing regardless
    of whether the PDF contains embedded text. Useful for documents with
    low-quality embedded text or when higher quality OCR is needed.

    Args:
        file_id: ID of the file to reprocess with Cloud OCR

    Returns:
        Task ID and status information
    """
    try:
        # Find the file record
        query = db.query(FileRecord).filter(FileRecord.id == file_id)
        query = apply_owner_filter(query, request)
        file_record = query.first()

        if not file_record or not has_file_role(
            file_record, get_current_owner_id(request), db, minimum_role=FILE_SHARE_ROLE_EDITOR
        ):
            raise HTTPException(status_code=404, detail=f"File with ID {file_id} not found")

        # Prefer using the original_file_path if available, otherwise fall back to local_filename
        source_file = _reprocess_source_path(file_record)
        if not source_file:
            raise HTTPException(
                status_code=400,
                detail="File not found on disk (neither the original nor the local copy exists). Cannot reprocess.",
            )

        # Queue the file for processing with force_cloud_ocr=True
        task = process_document.delay(
            source_file,
            original_filename=file_record.original_filename,
            file_id=file_record.id,
            force_cloud_ocr=True,
        )

        logger.info(
            f"Reprocessing file with Cloud OCR: ID={file_record.id}, "
            f"Filename={file_record.original_filename}, TaskID={task.id}"
        )

        return {
            "status": "success",
            "message": "File queued for Cloud OCR reprocessing",
            "file_id": file_record.id,
            "filename": file_record.original_filename,
            "task_id": task.id,
            "force_cloud_ocr": True,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error reprocessing file {file_id} with Cloud OCR: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error reprocessing file with Cloud OCR: {str(e)}")


def _extract_text_from_pdf(file_path: str) -> str:
    """
    Extract text from a PDF file using pypdf.

    Args:
        file_path: Path to the PDF file

    Returns:
        Extracted text from all pages
    """
    import pypdf

    extracted_text = ""
    with open(file_path, "rb") as f:
        pdf_reader = pypdf.PdfReader(f)
        for page in pdf_reader.pages:
            extracted_text += page.extract_text() + "\n"
    return extracted_text


def _retry_pipeline_step(
    file_record: FileRecord, step_name: str, db: Session, *, refile: bool = False, locale: str | None = None
) -> dict:
    """
    Retry a specific pipeline processing step for a file.

    Supports restarting from intermediate pipeline steps:
    - process_document: Full reprocessing (skips duplicate check)
    - process_with_ocr: OCR processing (multi-provider)
    - process_with_azure_document_intelligence: OCR processing (legacy alias for process_with_ocr)
    - extract_metadata_with_gpt: Metadata extraction
    - embed_metadata_into_pdf: Metadata embedding

    Args:
        file_record: The FileRecord to reprocess
        step_name: Name of the pipeline step to retry
        db: Database session

    Returns:
        Dict with task ID and status information
    """
    file_id = file_record.id

    if step_name != "process_document":
        from app.utils.pipeline_stages import normalize_stage_name
        from app.utils.workflow_plan import workflow_stage_keys

        planned_stages = workflow_stage_keys(file_record)
        normalized_step = normalize_stage_name(step_name)
        if planned_stages is not None and normalized_step not in planned_stages:
            raise HTTPException(
                status_code=409,
                detail=f"Step {step_name} is not part of this file's recorded workflow plan",
            )

    if step_name == "process_document":
        # Full reprocessing with duplicate check bypass. Prefer the immutable original,
        # because the tmp working copy is removed after a successful embed.
        source_file = _reprocess_source_path(file_record)
        if not source_file:
            error_message = (
                "File not found on disk. Cannot retry. "
                f"Path checked: original_file_path={file_record.original_file_path!r}, "
                f"local_filename={file_record.local_filename!r} (exists=False)"
            )
            logger.error(f"process_document retry failed for file {file_id}: {error_message}")
            raise HTTPException(status_code=400, detail=error_message)

        logger.info(f"Found file for process_document retry at: {source_file!r}")
        task = process_document.delay(
            source_file,
            original_filename=file_record.original_filename,
            file_id=file_id,
        )
    elif step_name in ("process_with_ocr", "process_with_azure_document_intelligence"):
        from app.tasks.process_with_ocr import process_with_ocr

        # OCR needs the file in workdir/tmp
        logger.info(f"Retrying process_with_ocr for file {file_id}: local_filename={file_record.local_filename!r}")
        if not file_record.local_filename:
            logger.error(f"OCR retry failed for file {file_id}: local_filename is None")
            raise HTTPException(status_code=400, detail="Local file path is None. Cannot retry OCR.")

        exists = os.path.exists(file_record.local_filename)
        logger.info(f"Checking local_filename: {file_record.local_filename!r}, exists={exists}")
        if not exists:
            error_message = f"Local file not found on disk. Cannot retry OCR. Path checked: local_filename={file_record.local_filename!r} (exists=False)"
            logger.error(f"OCR retry failed for file {file_id}: {error_message}")
            raise HTTPException(status_code=400, detail=error_message)

        logger.info(f"Found file for OCR retry at: {file_record.local_filename!r}")
        filename = os.path.basename(file_record.local_filename)
        task = process_with_ocr.delay(filename, file_id)
    elif step_name == "extract_metadata_with_gpt":
        from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt

        logger.info(
            f"Retrying extract_metadata_with_gpt for file {file_id}: local_filename={file_record.local_filename!r}"
        )
        if not file_record.local_filename:
            logger.error(f"Metadata extraction retry failed for file {file_id}: local_filename is None")
            raise HTTPException(
                status_code=400,
                detail="Local file path is None. Cannot retry metadata extraction.",
            )

        exists = os.path.exists(file_record.local_filename)
        logger.info(f"Checking local_filename: {file_record.local_filename!r}, exists={exists}")
        if not exists:
            error_message = f"Local file not found on disk. Cannot retry metadata extraction. Path checked: local_filename={file_record.local_filename!r} (exists=False)"
            logger.error(f"Metadata extraction retry failed for file {file_id}: {error_message}")
            raise HTTPException(status_code=400, detail=error_message)

        logger.info(f"Found file for metadata extraction retry at: {file_record.local_filename!r}")
        extracted_text = _extract_text_from_pdf(file_record.local_filename)
        filename = os.path.basename(file_record.local_filename)
        task = extract_metadata_with_gpt.delay(filename, extracted_text, file_id)
    elif step_name == "embed_metadata_into_pdf" and refile:
        from app.tasks.embed_metadata_into_pdf import embed_metadata_into_pdf

        # A refile needs the existing searchable PDF. Never guess a temporary path
        # from a basename, or give this request to the AI extraction retry below.
        metadata = text_repair.public_metadata(stored_metadata(file_record))
        if not metadata:
            raise HTTPException(status_code=409, detail=translate("metadata.missing", locale))
        workdir = Path(settings.workdir).resolve()
        for path in (file_record.processed_file_path, file_record.local_filename, file_record.original_file_path):
            if not path:
                continue
            pdf = Path(path)
            if (
                pdf.suffix.lower() == ".pdf"
                and not pdf.is_symlink()
                and pdf.resolve().is_relative_to(workdir)
                and pdf.is_file()
            ):
                task = embed_metadata_into_pdf.delay(
                    str(pdf), file_record.ocr_text or "", metadata, file_id, refile=True
                )
                break
        else:
            raise HTTPException(status_code=409, detail=translate("metadata.pdf_missing", locale))
    elif step_name == "embed_metadata_into_pdf":
        from app.tasks.extract_metadata_with_gpt import (
            extract_metadata_with_gpt as extract_metadata_task,
        )

        # Retrying embed requires re-running metadata extraction first, because
        # embed_metadata_into_pdf needs the actual metadata dict (not empty).
        # Re-trigger extract_metadata_with_gpt which will chain into embed_metadata_into_pdf.

        # Log all database path values at the start
        logger.info(
            f"Retrying embed_metadata_into_pdf for file {file_id}: "
            f"local_filename={file_record.local_filename!r}, "
            f"processed_file_path={file_record.processed_file_path!r}, "
            f"original_file_path={file_record.original_file_path!r}"
        )

        # Check for file in multiple locations:
        # 1. Original location in tmp (file_record.local_filename)
        # 2. Processed location (file_record.processed_file_path)
        # 3. Original immutable copy (file_record.original_file_path)
        # 4. Fallback to workdir/tmp/<basename>
        file_path = None
        checked_paths = []

        # Check 1: local_filename (original tmp location)
        if file_record.local_filename:
            exists = os.path.exists(file_record.local_filename)
            checked_paths.append(f"local_filename={file_record.local_filename!r} (exists={exists})")
            logger.info(f"Checking local_filename: {file_record.local_filename!r}, exists={exists}")
            if exists:
                file_path = file_record.local_filename

        # Check 2: processed_file_path
        if not file_path and file_record.processed_file_path:
            exists = os.path.exists(file_record.processed_file_path)
            checked_paths.append(f"processed_file_path={file_record.processed_file_path!r} (exists={exists})")
            logger.info(f"Checking processed_file_path: {file_record.processed_file_path!r}, exists={exists}")
            if exists:
                file_path = file_record.processed_file_path

        # Check 3: original_file_path (immutable copy in workdir/original/)
        if not file_path and file_record.original_file_path:
            exists = os.path.exists(file_record.original_file_path)
            checked_paths.append(f"original_file_path={file_record.original_file_path!r} (exists={exists})")
            logger.info(f"Checking original_file_path: {file_record.original_file_path!r}, exists={exists}")
            if exists:
                file_path = file_record.original_file_path

        # Check 4: Fallback to workdir/tmp/<basename>
        if not file_path and file_record.local_filename:
            workdir = settings.workdir
            tmp_dir = os.path.join(workdir, "tmp")
            fallback_path = os.path.join(tmp_dir, os.path.basename(file_record.local_filename))
            exists = os.path.exists(fallback_path)
            checked_paths.append(f"workdir_tmp_fallback={fallback_path!r} (exists={exists})")
            logger.info(f"Checking workdir/tmp fallback: {fallback_path!r}, exists={exists}")
            if exists:
                file_path = fallback_path

        if not file_path:
            paths_detail = "; ".join(checked_paths)
            error_message = f"File not found on disk. Cannot retry metadata embedding. Paths checked: {paths_detail}"
            logger.error(f"embed_metadata_into_pdf retry failed for file {file_id}: {error_message}")
            raise HTTPException(status_code=400, detail=error_message)

        logger.info(f"Found file for embed_metadata_into_pdf retry at: {file_path!r}")
        extracted_text = _extract_text_from_pdf(file_path)
        # Pass the full path to the task so it can locate the file
        task = extract_metadata_task.delay(file_path, extracted_text, file_id)
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported pipeline step: {step_name}")

    logger.info(f"Retrying pipeline step: FileID={file_record.id}, Step={step_name}, TaskID={task.id}")

    return {
        "status": "success",
        "message": translate("metadata.queued", locale) if refile else f"Pipeline step {step_name} queued for retry",
        "file_id": file_record.id,
        "subtask_name": step_name,
        "task_id": task.id,
    }


# Pipeline processing steps that can be retried from the failed step
_PIPELINE_RETRY_STEPS = {
    "process_document",
    "process_with_ocr",
    "process_with_azure_document_intelligence",
    "extract_metadata_with_gpt",
    "embed_metadata_into_pdf",
}


def _notion_delivery_uncertain(step: FileProcessingStep) -> bool:
    """A lost page-creation response must not trigger a second Notion page."""
    message = step.error_message or ""
    return "Notion page creation outcome is" in message or "Notion page was created, but" in message


def _global_upload_tasks(owner_id: str | None = None) -> dict[str, Any]:
    """Use one allowlist for delivery options and for retry dispatch."""
    if owner_id and settings.strict_user_destination_routing:
        return {}
    from app.tasks.upload_to_dropbox import upload_to_dropbox
    from app.tasks.upload_to_email import upload_to_email
    from app.tasks.upload_to_ftp import upload_to_ftp
    from app.tasks.upload_to_google_drive import upload_to_google_drive
    from app.tasks.upload_to_icloud import upload_to_icloud
    from app.tasks.upload_to_nextcloud import upload_to_nextcloud
    from app.tasks.upload_to_notion import upload_to_notion_global
    from app.tasks.upload_to_onedrive import upload_to_onedrive
    from app.tasks.upload_to_paperless import upload_to_paperless
    from app.tasks.upload_to_s3 import upload_to_s3
    from app.tasks.upload_to_s3_secondary import upload_to_s3_secondary
    from app.tasks.upload_to_sftp import upload_to_sftp
    from app.tasks.upload_to_sharepoint import upload_to_sharepoint
    from app.tasks.upload_to_webdav import upload_to_webdav

    return {
        "upload_to_dropbox": upload_to_dropbox,
        "upload_to_nextcloud": upload_to_nextcloud,
        "upload_to_paperless": upload_to_paperless,
        "upload_to_google_drive": upload_to_google_drive,
        "upload_to_onedrive": upload_to_onedrive,
        "upload_to_s3": upload_to_s3,
        "upload_to_s3_secondary": upload_to_s3_secondary,
        "upload_to_webdav": upload_to_webdav,
        "upload_to_ftp": upload_to_ftp,
        "upload_to_sftp": upload_to_sftp,
        "upload_to_email": upload_to_email,
        "upload_to_icloud": upload_to_icloud,
        **({} if settings.multi_user_enabled else {"upload_to_notion": upload_to_notion_global}),
        "upload_to_sharepoint": upload_to_sharepoint,
    }


def _queue_upload_retry(
    file_record: FileRecord, subtask_name: str, db: Session, *, backlog: bool = False, confirmed_missing: bool = False
) -> dict:
    """Queue one upload step again for an already processed file, without OCR or AI work.

    ``confirmed_missing``: a person looked in Notion and says that the page is not there.

    Raises ``HTTPException`` when the destination or the processed file is not
    available, or when a personal destination already has the document.
    """
    file_id = file_record.id
    # Personal destinations can be retried without repeating document processing.
    personal_destination_id = None
    if subtask_name.startswith("upload_to_user_integration_"):
        from app.models import DestinationDeliveryPart, IntegrationDirection, UserIntegration
        from app.tasks.upload_to_user_integration import upload_to_user_integration

        suffix = subtask_name.removeprefix("upload_to_user_integration_")
        if not suffix.isdecimal():
            raise HTTPException(status_code=400, detail="Invalid destination task name")
        personal_destination_id = int(suffix)
        destination = (
            db.query(UserIntegration)
            .filter(
                UserIntegration.id == personal_destination_id,
                UserIntegration.owner_id == file_record.owner_id,
                UserIntegration.direction == IntegrationDirection.DESTINATION,
                UserIntegration.is_active.is_(True),
            )
            .first()
        )
        if destination is None:
            raise HTTPException(status_code=404, detail="Active destination not found for this document")
        parts = (
            db.query(DestinationDeliveryPart).filter_by(file_id=file_id, integration_id=personal_destination_id).all()
        )
        if any(part.status in {"unknown", "sending"} for part in parts):
            raise HTTPException(
                status_code=409, detail="Delivery outcome is uncertain; check the destination before retrying"
            )
        if parts and all(part.status == "accepted" for part in parts):
            raise HTTPException(status_code=409, detail="This document was already delivered to this destination")

    if not backlog and not confirmed_missing:
        step = db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=subtask_name).first()
        if step and _notion_delivery_uncertain(step):
            raise HTTPException(status_code=409, detail=translate("delivery.notion_uncertain"))
    task_map = _global_upload_tasks(file_record.owner_id)
    if personal_destination_id is not None:
        task_map[subtask_name] = upload_to_user_integration

    if subtask_name not in task_map:
        all_valid = sorted(list(task_map.keys()) + sorted(_PIPELINE_RETRY_STEPS))
        raise HTTPException(
            status_code=400,
            detail=f"Invalid subtask name: {subtask_name}. Must be one of: {', '.join(all_valid)}",
        )

    # Check for processed file (upload tasks work with processed files)
    logger.info(
        f"Retrying upload task {subtask_name} for file {file_id}: "
        f"original_filename={file_record.original_filename!r}, "
        f"filehash={file_record.filehash!r}, "
        f"processed_file_path={file_record.processed_file_path!r}"
    )

    # Try to find the processed file using multiple strategies:
    # 1. DB-stored processed_file_path (most reliable - set during finalization)
    # 2. Hash-based path in processed dir
    # 3. Original filename with _processed suffix
    # 4. Original filename in processed dir
    try:
        stored = stored_delivery_source(file_record.processed_file_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=translate("delivery.missing_copy")) from exc
    file_path = str(stored) if stored else None
    checked_paths = [f"processed_file_path={file_record.processed_file_path!r} (exists={bool(stored)})"]

    # Check 2-4: Legacy path patterns in processed directory
    if not file_path:
        workdir = settings.workdir
        processed_dir = os.path.join(workdir, "processed")
        base_filename = os.path.splitext(file_record.original_filename)[0]
        legacy_paths = [
            os.path.join(processed_dir, f"{file_record.filehash}.pdf"),
            os.path.join(processed_dir, f"{base_filename}_processed.pdf"),
            os.path.join(processed_dir, file_record.original_filename),
        ]

        for path in legacy_paths:
            exists = os.path.exists(path)
            checked_paths.append(f"{path!r} (exists={exists})")
            logger.info(f"Checking processed file path: {path!r}, exists={exists}")
            if exists:
                file_path = path
                break

    if not file_path:
        paths_detail = "; ".join(checked_paths)
        error_message = f"Processed file not found. Cannot retry upload. Paths checked: {paths_detail}"
        logger.error(f"Upload retry failed for file {file_id}: {error_message}")
        raise HTTPException(status_code=400, detail=error_message)

    logger.info(f"Found processed file for upload retry at: {file_path!r}")
    # Queue the specific upload task
    upload_task = task_map[subtask_name]
    context = redelivery_owner.set((file_record.owner_id or "single-user") if backlog else None)
    try:
        if personal_destination_id is not None:
            task = upload_task.delay(file_path, personal_destination_id, file_id=file_id)
        elif subtask_name in {"upload_to_email", "upload_to_google_drive"}:
            # Their second positional parameters are recipients and include_metadata.
            task = upload_task.delay(file_path, file_id=file_id)
        else:
            task = upload_task.delay(file_path, file_id)
    finally:
        redelivery_owner.reset(context)

    logger.info(f"Retrying upload subtask: FileID={file_record.id}, Subtask={subtask_name}, TaskID={task.id}")

    return {
        "status": "success",
        "message": f"Upload task {subtask_name} queued for retry",
        "file_id": file_record.id,
        "subtask_name": subtask_name,
        "task_id": task.id,
    }


class RedeliverRequest(BaseModel):
    """Select a delivery mode for one previously failed destination."""

    destination: str = Field(max_length=100)
    mode: str = Field(max_length=20)


def _delivery_target(request: Request, file_id: int, destination: str, db: Session):
    from app.models import IntegrationDirection, IntegrationType, UserIntegration

    record = apply_owner_filter(db.query(FileRecord), request).filter_by(id=file_id).first()
    missing = HTTPException(status_code=404, detail=translate("delivery.not_found"))
    if not record or not has_file_role(record, get_current_owner_id(request), db, minimum_role=FILE_SHARE_ROLE_EDITOR):
        raise missing
    if record.superseded_by_id is not None:
        raise HTTPException(status_code=409, detail=translate("rescan.not_delivered"))
    step = db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=destination).first()
    if not step or not destination.startswith("upload_to_"):
        raise missing
    modes = ["as_is"]
    limit = None
    if destination.startswith("upload_to_user_integration_"):
        suffix = destination.removeprefix("upload_to_user_integration_")
        if not suffix.isdecimal() or len(suffix) > 18:
            raise missing
        target = (
            db.query(UserIntegration)
            .filter_by(
                id=int(suffix), owner_id=record.owner_id, direction=IntegrationDirection.DESTINATION, is_active=True
            )
            .first()
        )
        if not target:
            raise missing
        cfg = json.loads(target.config or "{}")
        email = target.integration_type == IntegrationType.EMAIL
        notion = target.integration_type == IntegrationType.NOTION and cfg.get("attach_pdf")
        if email or notion:
            if (record.processed_file_path or record.original_filename or "").lower().endswith(".pdf"):
                modes.extend(["shrink", "split"])
            from app.tasks.upload_to_notion import _document_url

            try:
                base = (cfg.get("public_url_base") if email else None) or cfg.get("document_url_base")
                if _document_url({"document_url_base": base}, file_id):
                    modes.append("link")
            except ValueError:
                pass
            if email:
                limit = cfg.get("max_message_size_bytes")
    elif destination not in _global_upload_tasks(record.owner_id):
        raise HTTPException(status_code=400, detail={"message": translate("delivery.unsupported"), "modes": []})
    size = record.file_size
    if record.processed_file_path and os.path.isfile(record.processed_file_path):
        size = os.path.getsize(record.processed_file_path)
    return record, step, {"modes": modes, "file_size": size, "limit_bytes": limit}


@router.get("/files/{file_id}/delivery-options")
@require_login
def delivery_options(request: Request, file_id: int, destination: str, db: DbSession):
    """Return modes for an authorized file and destination, without contacting providers."""
    return _delivery_target(request, file_id, destination, db)[2]


@router.post("/files/{file_id}/redeliver")
@require_login
def redeliver(request: Request, file_id: int, body: RedeliverRequest, db: DbSession):
    """Reserve one failed delivery and persist its choice before publishing the upload."""
    record, step, options = _delivery_target(request, file_id, body.destination, db)
    if body.mode not in options["modes"]:
        raise HTTPException(
            status_code=400, detail={"message": translate("delivery.unsupported"), "modes": options["modes"]}
        )
    if _notion_delivery_uncertain(step):
        raise HTTPException(status_code=409, detail=translate("delivery.notion_uncertain"))
    previous = step.error_message, step.delivery_override, step.completed_at
    waiting = db.query(FileProcessingStep).filter_by(id=step.id, status="failure", error_message=step.error_message)
    if not waiting.update(
        {"delivery_override": body.mode, "status": "pending", "error_message": None, "completed_at": None}
    ):
        raise HTTPException(status_code=409, detail=translate("delivery.busy"))
    db.commit()
    try:
        result = _queue_upload_retry(record, body.destination, db, backlog=True)
    except Exception as exc:
        db.rollback()
        db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=body.destination, status="pending").update(
            {
                "status": "failure",
                "error_message": previous[0],
                "delivery_override": previous[1],
                "completed_at": previous[2],
            }
        )
        db.commit()
        if isinstance(exc, HTTPException) and exc.status_code in {400, 404, 409}:
            raise
        raise HTTPException(status_code=503, detail=translate("delivery.queue_failed")) from exc
    close_delivery_questions(db, [file_id], get_current_owner_id(request))
    db.commit()
    invalidate_attention_counts(get_current_owner_id(request))
    return result


@router.post("/files/{file_id}/restore-superseded")
@require_login
def restore_superseded_file(request: Request, file_id: int, db: DbSession):
    """Bring back a file that a complete rescan replaced (#1399).

    The file returns to the documents list and to search. It is not delivered
    again automatically; use the delivery actions for that.
    """
    from app.utils.page_completeness import restore_superseded

    record = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id == file_id).first()
    if not record or not has_file_role(record, get_current_owner_id(request), db, minimum_role=FILE_SHARE_ROLE_EDITOR):
        raise HTTPException(status_code=404, detail=translate("rescan.not_found"))
    if record.superseded_by_id is None:
        raise HTTPException(status_code=409, detail=translate("rescan.not_superseded"))
    restore_superseded(db, record)
    db.commit()
    invalidate_attention_counts(get_current_owner_id(request))
    return {"status": "restored", "file_id": file_id}


@router.post("/files/{file_id}/retry-subtask")
@require_login
def retry_subtask(
    request: Request,
    file_id: int,
    db: DbSession,
    subtask_name: str = Query(
        ...,
        description="Name of the subtask to retry (e.g., 'upload_to_dropbox', 'extract_metadata_with_gpt')",
    ),
    confirmed_missing: bool = Query(
        default=False, description="You checked in Notion that the page of an unconfirmed upload does not exist"
    ),
):
    """
    Retry a specific failed subtask for a file.

    Supports both upload tasks (e.g., upload_to_dropbox) and pipeline processing
    steps (e.g., process_with_ocr, extract_metadata_with_gpt,
    embed_metadata_into_pdf).

    Args:
        file_id: ID of the file
        subtask_name: Name of the task to retry

    Returns:
        Task ID and status information
    """
    try:
        # Find the file record
        query = db.query(FileRecord).filter(FileRecord.id == file_id)
        query = apply_owner_filter(query, request)
        file_record = query.first()

        if not file_record or not has_file_role(
            file_record, get_current_owner_id(request), db, minimum_role=FILE_SHARE_ROLE_EDITOR
        ):
            raise HTTPException(status_code=404, detail=f"File with ID {file_id} not found")

        if subtask_name in _PIPELINE_RETRY_STEPS:
            result = _retry_pipeline_step(file_record, subtask_name, db)
        else:
            result = _queue_upload_retry(file_record, subtask_name, db, confirmed_missing=confirmed_missing)
            from app.utils.attention_items import KIND_DELIVERY, close_for_file

            close_for_file(db, KIND_DELIVERY, file_id, actor=get_current_owner_id(request), channel="web")
            db.commit()
        invalidate_attention_counts(get_current_owner_id(request))
        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error retrying subtask {subtask_name} for file {file_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error retrying subtask: {str(e)}")


@router.get("/files/{file_id}/preview")
@require_login
def get_file_preview(
    request: Request,
    file_id: int,
    db: DbSession,
    version: str = Query("original", description="original or processed"),
):
    """
    Get file content for preview (original or processed version).

    Args:
        file_id: ID of the file
        version: "original" for tmp file, "processed" for processed file

    Returns:
        File content for preview
    """
    from fastapi.responses import FileResponse

    try:
        # Find the file record
        query = db.query(FileRecord).filter(FileRecord.id == file_id)
        query = apply_owner_filter(query, request)
        file_record = query.first()

        if not file_record:
            raise HTTPException(status_code=404, detail=f"File with ID {file_id} not found")
        require_content(request, file_record)

        if version == "original":
            # Use the stored original_file_path first (persisted copy), then fall back to local_filename (tmp)
            file_path = None
            for path in [file_record.original_file_path, file_record.local_filename]:
                if path and os.path.exists(path):
                    file_path = path
                    break

            if not file_path:
                raise HTTPException(status_code=404, detail="Original file not found on disk")

        elif version == "processed":
            # Use the stored processed_file_path first, then fall back to guessing
            workdir = settings.workdir
            processed_dir = os.path.join(workdir, "processed")

            # Try to find the processed file (stored path first, then hash or UUID-based naming)
            base_filename = os.path.splitext(file_record.original_filename)[0]
            potential_paths = [
                file_record.processed_file_path,
                os.path.join(processed_dir, f"{file_record.filehash}.pdf"),
                os.path.join(processed_dir, f"{base_filename}_processed.pdf"),
                os.path.join(processed_dir, file_record.original_filename),
            ]

            file_path = None
            for path in potential_paths:
                if path and os.path.exists(path):
                    file_path = path
                    break

            if not file_path:
                raise HTTPException(status_code=404, detail="Processed file not found")
        else:
            raise HTTPException(
                status_code=400,
                detail="Invalid version parameter. Use 'original' or 'processed'",
            )

        declared_media_type = "application/pdf" if version == "processed" else file_record.mime_type

        # Return the file. Active uploaded formats are neutralized so a preview
        # cannot become a stored-XSS document under the DocuElevate origin.
        return FileResponse(
            path=file_path,
            media_type=safe_preview_media_type(declared_media_type, file_path),
            filename=file_record.original_filename,
            content_disposition_type="inline",
            headers={
                "X-Content-Type-Options": "nosniff",
            },
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error retrieving file preview: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error retrieving file preview: {str(e)}")


def _stamped_original(request: Request, db: Session, record: FileRecord, *, sent: bool = False) -> Response:
    """Send the original, or the file it was made from, and its time stamp in one container.

    The caller has checked that the user may see the file.
    """
    from fastapi.responses import FileResponse
    from starlette.background import BackgroundTask

    from app.utils.arrival_stamp import stamp_of, write_container

    source = str(record.original_file_path or "")
    # The stored file can have another type than the name the document arrived with.
    name = Path(sanitize_filename(record.original_filename or "document")).stem + Path(source).suffix.lower()
    if sent:
        name = name_of(record)
    stamp = stamp_of(db, record, sent=sent)
    container = write_container(stamp, name) if stamp else None
    if container is None:
        raise HTTPException(status_code=404, detail=translate("arrival_stamp.unavailable", _metadata_locale(request)))
    return FileResponse(
        path=container,
        media_type="application/vnd.etsi.asic-s+zip",
        filename=f"{Path(name).stem}.asics",
        headers={"Cache-Control": "private, no-store"},
        background=BackgroundTask(container.unlink, missing_ok=True),
    )


@router.get("/files/{file_id}/download")
@require_login
def download_file(
    request: Request,
    file_id: int,
    db: DbSession,
    version: str = Query(
        "processed",
        description="'processed' (default), 'original', 'stamped', 'sent', 'sent-stamped' or 'scan-archive' (owner only)",
    ),
):
    """
    Download a processed, original or verified scan archive as an attachment.

    Args:
        file_id: ID of the file
        version: "processed" (default), "original" for the raw upload, "stamped" for the original together with
            its time stamp in one ASiC-S container, "sent" and "sent-stamped" for the photo or Office file that
            the original was made from, or "scan-archive" for its owner.

    Returns:
        File content as attachment download
    """
    from fastapi.responses import FileResponse

    try:
        # Find the file record
        query = db.query(FileRecord).filter(FileRecord.id == file_id)
        query = apply_owner_filter(query, request)
        file_record = query.first()

        if version == "scan-archive":
            from app.utils.scan_archive import archive_download_path

            unavailable = HTTPException(
                status_code=404, detail=translate("scan_archive.unavailable", _metadata_locale(request))
            )
            requester = get_current_owner_id(request)
            if not file_record or get_file_role(file_record, requester, db) != "owner":
                raise unavailable
            archive = archive_download_path(file_record, requester)
            if not archive:
                raise unavailable
            require_content(request, file_record)
            return FileResponse(
                path=archive,
                media_type="application/pdf",
                filename=f"scan-{file_id}-2u.pdf",
                headers={"Cache-Control": "private, no-store"},
            )

        if not file_record:
            raise HTTPException(status_code=404, detail=f"File with ID {file_id} not found")
        require_content(request, file_record)

        if version in ("stamped", "sent-stamped"):
            return _stamped_original(request, db, file_record, sent=version == "sent-stamped")

        if version == "sent":
            sent = stored_file(file_record.sent_file_path)
            if sent is None:
                raise HTTPException(status_code=404, detail="The file as it was sent is not stored")
            return FileResponse(
                path=sent,
                media_type="application/octet-stream",
                filename=name_of(file_record),
                headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
            )

        if version == "original":
            # Use the stored original_file_path first (persisted copy), then fall back to local_filename (tmp)
            file_path = None
            for path in [file_record.original_file_path, file_record.local_filename]:
                if path and os.path.exists(path):
                    file_path = path
                    break

            if not file_path:
                raise HTTPException(status_code=404, detail="Original file not found on disk")

        elif version == "processed":
            # Use the stored processed_file_path first, then fall back to guessing
            workdir = settings.workdir
            processed_dir = os.path.join(workdir, "processed")

            # Try to find the processed file (stored path first, then hash or UUID-based naming)
            base_filename = os.path.splitext(file_record.original_filename)[0]
            potential_paths = [
                file_record.processed_file_path,
                os.path.join(processed_dir, f"{file_record.filehash}.pdf"),
                os.path.join(processed_dir, f"{base_filename}_processed.pdf"),
                os.path.join(processed_dir, file_record.original_filename),
            ]

            file_path = None
            for path in potential_paths:
                if path and os.path.exists(path):
                    file_path = path
                    break

            if not file_path:
                raise HTTPException(status_code=404, detail="Processed file not found")
        else:
            raise HTTPException(
                status_code=400,
                detail=translate("scan_archive.invalid_version", _metadata_locale(request)),
            )

        # Return the file with attachment disposition to trigger download
        return FileResponse(
            path=file_path,
            media_type="application/pdf" if version == "processed" else (file_record.mime_type or "application/pdf"),
            filename=file_record.original_filename,
            content_disposition_type="attachment",
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error downloading file: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error downloading file: {str(e)}")


async def _save_upload_file_chunks(file: UploadFile, target_path: str, max_size: int) -> int:
    """Save an uploaded file in chunks and enforce the maximum size limit."""
    try:
        written_size = 0
        with open(target_path, "wb") as f:
            chunk_size = 65536  # 64 KB chunks
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                written_size += len(chunk)
                if written_size > max_size:
                    # Exceeded limit mid-stream; clean up and reject
                    f.close()
                    os.remove(target_path)
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large: exceeded {max_size} bytes during upload. "
                        f"See SECURITY_AUDIT.md for configuration details.",
                    )
                f.write(chunk)
        return written_size
    except HTTPException:
        raise
    except Exception as e:
        if os.path.exists(target_path):
            os.remove(target_path)
        raise HTTPException(status_code=500, detail=f"Failed to save file: {e}")


def _check_for_exact_duplicate(
    db: DbSession,
    target_path: str,
    safe_filename: str,
    owner_id: str | None = None,
) -> dict | None:
    """Check for an exact duplicate of the uploaded file.

    Returns a dict with duplicate info when the file's SHA-256 hash matches an
    already-processed document, or ``None`` when no duplicate is found (or
    deduplication is disabled).
    """
    if not settings.enable_deduplication:
        return None

    try:
        filehash = hash_file(target_path)
        query = db.query(FileRecord).filter(FileRecord.filehash == filehash, FileRecord.is_duplicate.is_(False))
        # A global duplicate probe leaks another tenant's document ID and
        # filename and prevents the new tenant from obtaining an independently
        # owned record.  Deduplication in multi-user mode is therefore scoped
        # to the uploading owner.  Storage-level blob deduplication can still
        # be introduced later behind an opaque, tenant-safe abstraction.
        if settings.multi_user_enabled:
            query = query.filter(FileRecord.owner_id == owner_id)
        existing = query.order_by(FileRecord.id.asc()).first()
        if existing:
            logger.info(f"Exact duplicate detected on upload: '{safe_filename}' matches file ID {existing.id}")
            return {
                "duplicate_type": "exact",
                "original_file_id": existing.id,
                "original_filename": existing.original_filename,
                "message": (
                    "This file is an exact duplicate of an already-processed document. "
                    "It has not been queued for processing again."
                ),
            }
    except Exception as e:
        logger.warning(f"Duplicate check failed for uploaded file '{safe_filename}': {e}")

    return None


@router.post("/ui-upload")
@require_login
async def ui_upload(
    request: Request,
    db: DbSession,
    file: UploadFile = File(...),
    _rate_ok: None = Depends(require_upload_rate_limit),
):
    """Endpoint to accept a user-uploaded file and enqueue it for processing."""
    ensure_intake_capacity()
    workdir = settings.workdir

    # Early size check: reject before reading the body if Content-Length is known
    max_size = settings.max_upload_size
    content_length_header = request.headers.get("content-length")
    if content_length_header is not None:
        try:
            declared_size = int(content_length_header)
            if declared_size > max_size:
                raise HTTPException(
                    status_code=413,
                    detail=f"File too large: declared size {declared_size} bytes exceeds maximum "
                    f"{max_size} bytes. See SECURITY_AUDIT.md for configuration details.",
                )
        except ValueError:
            pass  # Malformed header; proceed and check actual size after reading

    # Sanitize the complete untrusted filename.  Sanitizing before any
    # platform-specific basename operation handles both slash conventions.
    safe_filename = sanitize_filename(file.filename)
    require_upload_conversion(request, safe_filename, file.content_type)

    # Generate a unique filename with UUID to prevent overwriting and filename conflicts
    unique_id = str(uuid.uuid4())
    # Keep the original extension if present
    if "." in safe_filename:
        file_extension = safe_filename.rsplit(".", 1)[1]
        target_filename = f"{unique_id}.{file_extension}"
    else:
        target_filename = unique_id

    # Store both the safe original name and the unique name
    target_path = os.path.join(workdir, target_filename)

    # Determine the owner_id for multi-user document isolation
    upload_owner_id = get_document_upload_owner_id(request)
    filing = upload_target(db, request, upload_owner_id)

    # Enforce subscription tier upload quotas (multi-user mode only) BEFORE writing the file
    # so that users who have exceeded their quota do not waste bandwidth or disk I/O.
    if settings.multi_user_enabled and upload_owner_id:
        from app.utils.subscription import QuotaExceeded, check_upload_allowed, get_user_tier_id

        tier_id = get_user_tier_id(db, upload_owner_id)
        try:
            check_upload_allowed(db, upload_owner_id, tier_id, locale=detect_language(request))
        except QuotaExceeded as qe:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail=str(qe),
            )

    # Read file in chunks to avoid loading the entire body into memory at once,
    # enforcing the size limit during the read so memory usage stays bounded.
    try:
        written_size = 0
        async with aiofiles.open(target_path, "wb") as f:
            chunk_size = 65536  # 64 KB chunks
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                written_size += len(chunk)
                if written_size > max_size:
                    # Exceeded limit mid-stream; clean up and reject
                    await f.close()
                    os.remove(target_path)
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large: exceeded {max_size} bytes during upload. "
                        f"See SECURITY_AUDIT.md for configuration details.",
                    )
                await f.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        if os.path.exists(target_path):
            os.remove(target_path)
        raise HTTPException(status_code=500, detail=f"Failed to save file: {e}")

    # Log the mapping between original and safe filename
    logger.info(f"Saved uploaded file '{safe_filename}' as '{target_filename}'")
    file_size = written_size

    # Plain XML is accepted only when it is an e-invoice (#1559); anything else is refused as before.
    if is_xml(safe_filename, file.content_type) and invoice_xml_from_file(target_path) is None:
        os.remove(target_path)
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=translate("einvoice.not_an_invoice", detect_language(request)),
        )

    # ── Early duplicate rejection ──────────────────────────────────────────
    # Check for exact duplicates (same SHA-256 hash) BEFORE enqueuing a
    # processing task.  When deduplication is enabled and the file already
    # exists, we skip processing entirely, clean up the temp file, and
    # return the existing file's information to the caller.
    exact_duplicate = _check_for_exact_duplicate(db, target_path, safe_filename, upload_owner_id)
    if exact_duplicate:
        # Remove the just-saved temp file — it's a duplicate.
        try:
            os.remove(target_path)
        except OSError:
            pass
        return {
            "status": "duplicate",
            "original_filename": safe_filename,
            "stored_filename": target_filename,
            "duplicate_of": exact_duplicate,
        }

    # Determine if the file is a PDF or needs conversion
    mime_type, _ = mimetypes.guess_type(target_path)
    file_ext = os.path.splitext(target_path)[1].lower()

    # Check if it's a PDF by extension or MIME type
    is_pdf = file_ext == ".pdf" or mime_type == "application/pdf"

    # Check if file splitting is needed (only for PDFs)
    from app.utils.file_splitting import should_split_file

    should_split = is_pdf and should_split_file(target_path, settings.max_single_file_size)

    if should_split:
        # File needs to be split before processing
        from app.utils.file_splitting import split_pdf_by_size

        try:
            logger.info(
                f"File {target_path} ({file_size} bytes) exceeds max_single_file_size "
                f"({settings.max_single_file_size} bytes). Splitting..."
            )
            split_files = split_pdf_by_size(target_path, settings.max_single_file_size)
            logger.info(f"Split {target_path} into {len(split_files)} parts")

            # Queue each split file for processing
            task_ids = []
            for split_file in split_files:
                split_filename = os.path.basename(split_file)
                task = process_document.delay(
                    split_file, original_filename=split_filename, owner_id=upload_owner_id, **filing
                )
                task_ids.append(task.id)
                logger.info(f"Enqueued split PDF part for processing: {split_file}")

            # Remove the original file after successful splitting
            os.remove(target_path)
            operation_id = _record_upload_operation(db, request, task_ids)

            return {
                "task_ids": task_ids,
                "operation_id": operation_id,
                "status": "queued",
                "original_filename": safe_filename,
                "stored_filename": target_filename,
                "split_into_parts": len(split_files),
                "message": f"File split into {len(split_files)} parts for processing",
            }
        except Exception as e:
            logger.exception(f"Failed to split file {target_path}: {str(e)}")
            # Fall back to processing the whole file
            logger.warning(f"Falling back to processing whole file due to split error: {str(e)}")
            should_split = False

    if is_pdf and not should_split:
        # If it's a PDF, process directly
        task = process_document.delay(target_path, original_filename=safe_filename, owner_id=upload_owner_id, **filing)
        logger.info(f"Enqueued PDF for processing: {target_path}")
    elif mime_type in IMAGE_MIME_TYPES or file_ext in {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".bmp",
        ".tiff",
        ".tif",
        ".webp",
        ".svg",
        ".heic",
        ".heif",
    }:
        # If it's an image, convert to PDF first
        task = convert_to_pdf.delay(target_path, original_filename=safe_filename, owner_id=upload_owner_id, **filing)
        logger.info(f"Enqueued image for PDF conversion: {target_path}")
    elif mime_type in ALLOWED_MIME_TYPES or file_ext in ALLOWED_EXTENSIONS:
        # Office document, HTML, Markdown, or other Gotenberg-supported format
        task = convert_to_pdf.delay(target_path, original_filename=safe_filename, owner_id=upload_owner_id, **filing)
        logger.info(f"Enqueued document for PDF conversion: {target_path}")
    else:
        # For any other file type, attempt conversion but log a warning
        logger.warning(f"Unsupported MIME type {mime_type} for {target_path}, attempting conversion")
        task = convert_to_pdf.delay(target_path, original_filename=safe_filename, owner_id=upload_owner_id, **filing)

    operation_id = _record_upload_operation(db, request, [task.id])
    return {
        "task_id": task.id,
        "operation_id": operation_id,
        "status": "queued",
        "original_filename": safe_filename,
        "stored_filename": target_filename,
    }


# ---------------------------------------------------------------------------
# Document ownership / claim endpoints
# ---------------------------------------------------------------------------


@router.post("/files/{file_id}/claim")
@require_login
def claim_file(request: Request, file_id: int, db: DbSession):
    """
    Claim an unowned document for the current user.

    Only documents with ``owner_id IS NULL`` can be claimed.  The requesting
    user's identifier is written into ``owner_id``.  In single-user mode
    the endpoint is a no-op (returns the file unchanged).
    """
    if not settings.multi_user_enabled:
        raise HTTPException(status_code=400, detail="Multi-user mode is not enabled")

    owner_id = get_current_owner_id(request)
    if owner_id is None:
        raise HTTPException(status_code=401, detail="Authentication required to claim a document")

    file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if not file_record:
        raise HTTPException(status_code=404, detail=f"File record with ID {file_id} not found")

    if file_record.owner_id is not None:
        if file_record.owner_id == owner_id:
            return {"status": "already_owned", "message": "You already own this document", "file_id": file_id}
        raise HTTPException(status_code=403, detail="This document is already owned by another user")

    from app.utils.tribe_scope import ensure_personal_scope

    tenant_id, tribe_id = ensure_personal_scope(db, owner_id, file_record.tenant_id)
    file_record.owner_id = owner_id
    file_record.tenant_id = tenant_id
    file_record.tribe_id = tribe_id
    file_record.filing_tribe_id = None
    try:
        delete_password_logs(db, [file_id])
        follow_owner(db, file_record)
        follow_letter(db, file_record)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.exception(f"Error claiming file {file_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to claim document")

    logger.info("File %d claimed by user", file_id)
    return {"status": "success", "message": "Document claimed successfully", "file_id": file_id, "owner_id": owner_id}


@router.post("/files/bulk-claim")
@require_login
def bulk_claim_files(request: Request, file_ids: list[int], db: DbSession):
    """
    Claim multiple unowned documents for the current user.

    Only documents with ``owner_id IS NULL`` will be claimed.  Documents
    already owned (by anyone) are skipped and reported in ``skipped``.
    """
    if not settings.multi_user_enabled:
        raise HTTPException(status_code=400, detail="Multi-user mode is not enabled")

    owner_id = get_current_owner_id(request)
    if owner_id is None:
        raise HTTPException(status_code=401, detail="Authentication required to claim documents")

    file_records = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id.in_(file_ids)), request).all()
    if not file_records:
        raise HTTPException(status_code=404, detail="No files found with the provided IDs")

    claimed = []
    skipped = []
    from app.utils.tribe_scope import ensure_personal_scope

    for rec in file_records:
        if rec.owner_id is None:
            tenant_id, tribe_id = ensure_personal_scope(db, owner_id, rec.tenant_id)
            rec.owner_id = owner_id
            rec.tenant_id = tenant_id
            rec.tribe_id = tribe_id
            rec.filing_tribe_id = None
            follow_owner(db, rec)
            follow_letter(db, rec)
            claimed.append(rec.id)
        else:
            skipped.append({"file_id": rec.id, "reason": "already owned"})

    try:
        if claimed:
            delete_password_logs(db, claimed)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.exception(f"Error during bulk claim: {e}")
        raise HTTPException(status_code=500, detail="Failed to claim documents")

    logger.info("Bulk claim: claimed=%s, skipped=%s", claimed, [s["file_id"] for s in skipped])
    return {
        "status": "success",
        "claimed_count": len(claimed),
        "claimed_ids": claimed,
        "skipped": skipped,
        "owner_id": owner_id,
    }


@router.post("/files/assign-owner")
@require_login
def assign_owner(
    request: Request,
    db: DbSession,
    owner_id: str = Query(...),
    file_ids: list[int] | None = Query(None),
):
    """
    Tribe-admin-only: assign an owner to unclaimed documents.

    If ``file_ids`` is provided, only those files are updated.  If omitted,
    **all** currently unowned documents (``owner_id IS NULL``) are assigned
    to the given ``owner_id``.
    """
    if not settings.multi_user_enabled:
        raise HTTPException(status_code=400, detail="Multi-user mode is not enabled")

    actor_id = get_current_owner_id(request)
    if not actor_id:
        raise HTTPException(status_code=403, detail="A stable Tribe administrator identity is required")

    if not owner_id or not owner_id.strip():
        raise HTTPException(status_code=422, detail="owner_id must be a non-empty string")
    owner_id = owner_id.strip()

    requested_ids = set(file_ids or [])
    query = apply_owner_filter(db.query(FileRecord), request).filter(
        FileRecord.owner_id.is_(None),
        FileRecord.is_private.is_(False),
    )
    if file_ids is not None:
        query = query.filter(FileRecord.id.in_(requested_ids))
    candidates = query.all()

    # A platform-admin bit is not a document authorization grant. Ownership
    # assignment is accepted only inside Tribes where the actor is explicitly
    # delegated as an administrator and the new owner is already a member.
    actor_scopes = {
        (tenant_id, tribe_id)
        for tenant_id, tribe_id in db.query(TribeMembership.tenant_id, TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == actor_id, TribeMembership.role == "admin")
        .all()
    }
    if not actor_scopes:
        raise HTTPException(status_code=403, detail="Tribe administrator access is required")
    target_scopes = {
        (tenant_id, tribe_id)
        for tenant_id, tribe_id in db.query(TribeMembership.tenant_id, TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == owner_id)
        .all()
    }
    assignable = [
        record
        for record in candidates
        if (record.tenant_id, record.tribe_id) in actor_scopes and (record.tenant_id, record.tribe_id) in target_scopes
    ]

    if file_ids is not None and {record.id for record in assignable} != requested_ids:
        # Keep cross-tenant/Tribe existence opaque and avoid surprising partial
        # reassignment when one selected document is outside the delegated scope.
        raise HTTPException(status_code=404, detail="One or more assignable files were not found")

    for file_record in assignable:
        file_record.owner_id = owner_id
        follow_owner(db, file_record)
        follow_letter(db, file_record)
    updated = len(assignable)

    try:
        if assignable:
            delete_password_logs(db, [record.id for record in assignable])
        db.commit()
    except Exception as e:
        db.rollback()
        logger.exception(f"Error assigning owner: {e}")
        raise HTTPException(status_code=500, detail="Failed to assign owner")

    logger.info("Admin assigned owner to %d file(s)", updated)
    return {
        "status": "success",
        "message": f"Assigned owner to {updated} document(s)",
        "updated_count": updated,
        "owner_id": owner_id,
    }


# ---------------------------------------------------------------------------
# Pipeline assignment
# ---------------------------------------------------------------------------


@router.post("/files/{file_id}/assign-pipeline")
@require_login
def assign_pipeline_to_file(
    request: Request,
    file_id: int,
    db: DbSession,
    pipeline_id: int | None = None,
):
    """Assign (or remove) a processing pipeline from a file.

    Path Parameters:
        file_id: The file to update.

    Query / Body Parameters:
        pipeline_id: The pipeline to assign.  Pass ``null`` or omit to clear the
            assignment (the system default will be used for future processing).

    Returns:
        A summary dict with the file_id and updated pipeline_id.

    Raises:
        HTTPException 404: If the file or pipeline does not exist / is not
            accessible to the current user.
    """
    from app.auth import get_current_user, get_current_user_id
    from app.models import Pipeline

    user = get_current_user(request)
    user_id: str = get_current_user_id(request)

    is_admin_user = bool(user and user.get("is_admin"))

    file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if not file_record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    # Non-admins may only update files they own (or unowned files in single-user mode)
    owner_id = get_current_owner_id(request)
    if not is_admin_user and file_record.owner_id is not None and file_record.owner_id != owner_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    if pipeline_id is not None:
        pipeline = db.query(Pipeline).filter(Pipeline.id == pipeline_id).first()
        if not pipeline:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pipeline not found")
        # Check access: users can only assign their own pipelines or system pipelines (owner_id=None)
        if not is_admin_user and pipeline.owner_id is not None and pipeline.owner_id != user_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pipeline not found")

    file_record.pipeline_id = pipeline_id
    file_record.pipeline_routing_rule_id = None
    if pipeline_id is None:
        file_record.pipeline_assignment_source = "default"
        file_record.pipeline_assignment_reason = "Manual assignment cleared; using the owner or system default profile"
    else:
        file_record.pipeline_assignment_source = "manual"
        file_record.pipeline_assignment_reason = "Processing profile manually assigned through the API"

    try:
        db.commit()
        db.refresh(file_record)
    except Exception as exc:
        db.rollback()
        logger.exception(f"Failed to assign pipeline to file id={file_id}: {exc}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to assign pipeline")

    logger.info(f"Pipeline {pipeline_id!r} assigned to file id={file_id}")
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
        logger.warning("Failed to dispatch document.routed webhook after pipeline assignment: %s", webhook_exc)
    return {"file_id": file_id, "pipeline_id": file_record.pipeline_id}
