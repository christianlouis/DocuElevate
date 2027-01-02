"""
File management views for displaying and managing files.
"""

import hashlib
import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.services.document_signatures import report_of
from app.services.pdf_damage import damage_of
from app.utils.active_tribe import apply_tribe_view
from app.utils.ai_quality import quality_info
from app.utils.attention import CAUSE_PASSWORD, failure_details, failure_for_file
from app.utils.cache import cache_get, cache_set
from app.utils.destination_rules import describe_skip
from app.utils.feature_usage import record_use
from app.utils.features import feature_availability, require_feature
from app.utils.file_labels import document_list_labels
from app.utils.file_queries import apply_destination_filter, apply_search_filter, apply_status_filter, apply_tag_filter
from app.utils.file_status import get_files_processing_status
from app.utils.i18n import detect_language, translate
from app.utils.metadata_prompt import filename_date
from app.utils.page_completeness import completeness_detail
from app.utils.pipeline_stages import (
    ALWAYS_SHOW_STAGES as _ALWAYS_SHOW_STAGES,
)
from app.utils.pipeline_stages import (
    normalize_stage_name,
    stage_keys_for_pipeline_steps,
)
from app.utils.processing_logs import visible_processing_logs
from app.utils.similarity import effective_near_duplicate_threshold, embedding_signature, signature_matches_condition
from app.utils.stuck_documents import reason_texts
from app.utils.trash import retention_days
from app.utils.user_scope import apply_owner_filter, get_current_owner_id
from app.views.base import APIRouter, get_db, logger, redirect_to_moved_page, require_login, templates
from app.views.merge_review import count_open_merge_proposals
from app.views.next_find import next_find_page
from app.views.next_letter import next_letter_page
from app.views.split_review import count_open_split_proposals

router = APIRouter()

# Error message constants
_FILE_NOT_FOUND = "File not found"


def _resolve_owner_context(request: Request, file_record, db: Session) -> dict:
    """Return owner display info and the current user's effective role.

    Returns a dict with:
    - ``current_user_role``: one of "owner" / "editor" / "viewer" / None
    - ``owner_display``: human-readable owner string (display_name or user_id)
    - ``multi_user_enabled``: whether multi-user mode is active
    """
    from app.config import settings
    from app.models import UserProfile
    from app.utils.user_scope import get_current_owner_id, get_file_role

    multi_user_enabled = settings.multi_user_enabled

    current_owner_id = get_current_owner_id(request)
    current_user_role = get_file_role(file_record, current_owner_id, db)

    # Build a human-readable owner label
    if file_record.owner_id:
        profile = db.query(UserProfile).filter(UserProfile.user_id == file_record.owner_id).first()
        owner_display: str | None = profile.display_name if profile and profile.display_name else file_record.owner_id
    else:
        owner_display = None  # No owner (unowned)

    return {
        "current_user_role": current_user_role,
        "owner_display": owner_display,
        "multi_user_enabled": multi_user_enabled,
    }


# Filters of the documents list, in the order of their chips.
_FILTER_KEYS = ("status", "mime_type", "date_from", "date_to", "storage_provider", "tags", "ocr_quality")


def _active_filter_chips(params: dict[str, str]) -> list[dict[str, str]]:
    """Describe each active filter with the URL that removes it.

    ``params`` holds every non-default query parameter of the current list
    (search, filters, sorting, page size). The removal URL keeps all of them
    except the filter itself and starts again on the first page.
    """
    chips = []
    for key in _FILTER_KEYS:
        value = params.get(key)
        if not value:
            continue
        rest = {k: v for k, v in params.items() if k != key}
        chips.append({"key": key, "value": value, "remove_url": "/files" + (f"?{urlencode(rest)}" if rest else "")})
    return chips


@router.get("/files")
@require_login
def files_page(
    request: Request,
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=200),
    sort_by: str = Query("created_at"),
    sort_order: str = Query("desc"),
    search: Optional[str] = Query(None),
    mime_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    storage_provider: Optional[str] = Query(None),
    tags: Optional[str] = Query(None),
    ocr_quality: Optional[str] = Query(None),
):
    """
    Return the 'files.html' template with server-side pagination, sorting, and filtering
    """
    from app.config import settings

    page_in_new_interface = next_find_page(request, db)
    if page_in_new_interface is not None:
        return page_in_new_interface

    try:
        # Import the model here to avoid circular imports
        from sqlalchemy import asc, desc

        from app.models import FileRecord

        # Start with base query
        query = apply_tribe_view(apply_owner_filter(db.query(FileRecord), request), request)

        # One search field: file name, plus full text when the search index is available
        query = apply_search_filter(query, db, request, search)

        # Apply MIME type filter
        if mime_type:
            query = query.filter(FileRecord.mime_type == mime_type)

        # Apply date range filters
        if date_from:
            try:
                dt_from = datetime.fromisoformat(date_from).replace(tzinfo=timezone.utc)
                query = query.filter(FileRecord.created_at >= dt_from)
            except ValueError:
                pass  # Silently ignore invalid dates in view

        if date_to:
            try:
                dt_to = datetime.fromisoformat(date_to).replace(tzinfo=timezone.utc)
                query = query.filter(FileRecord.created_at <= dt_to)
            except ValueError:
                pass

        # Apply destination filter: delivered there, or (with status=delivery_incomplete) failed there
        query = apply_destination_filter(query, db, storage_provider, status)

        query = apply_tag_filter(query, db, tags)

        # Apply OCR quality filter
        if ocr_quality == "poor":
            # Files scored below the configured threshold
            threshold = settings.text_quality_threshold
            query = query.filter(
                FileRecord.ocr_quality_score.isnot(None),
                FileRecord.ocr_quality_score < threshold,
            )
        elif ocr_quality == "good":
            threshold = settings.text_quality_threshold
            query = query.filter(
                FileRecord.ocr_quality_score.isnot(None),
                FileRecord.ocr_quality_score >= threshold,
            )
        elif ocr_quality == "unchecked":
            query = query.filter(FileRecord.ocr_quality_score.is_(None))

        # Apply status filter (before pagination for correct counts)
        query = apply_status_filter(query, db, status)

        # Get total count before pagination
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

        # Get processing status for all files efficiently (avoids N+1)
        file_ids = [f.id for f in files]
        statuses = get_files_processing_status(db, file_ids)

        # Add status to each file
        files_with_status = []
        for file in files:
            file_status = statuses.get(file.id, {})
            file.processing_status = file_status.get("status", "pending")
            file.failed_destinations = [d for d in file_status.get("destinations", []) if d.get("status") == "failure"]
            file.failure_reason = None
            file.list_labels = document_list_labels(file)
            files_with_status.append(file)

        # Why a document needs attention (shown next to the status)
        failed_ids = [f.id for f in files_with_status if f.processing_status == "failed"]
        failure_reasons = failure_details(db, failed_ids)
        for file in files_with_status:
            file.failure_reason = failure_reasons.get(file.id)

        # Non-default query parameters, used for the filter chips
        current_params = {
            key: value
            for key, value in (
                ("search", (search or "").strip()),
                ("status", status),
                ("mime_type", mime_type),
                ("date_from", date_from),
                ("date_to", date_to),
                ("storage_provider", storage_provider),
                ("tags", tags),
                ("ocr_quality", ocr_quality),
                ("sort_by", sort_by if sort_by != "created_at" else ""),
                ("sort_order", sort_order if sort_order != "desc" else ""),
                ("per_page", str(per_page) if per_page != 25 else ""),
            )
            if value
        }

        # Calculate pagination info
        total_pages = (total_items + per_page - 1) // per_page

        # Get unique MIME types for filter dropdown (cached)
        mime_types = cache_get("mime_types")
        if mime_types is None:
            raw = db.query(FileRecord.mime_type).distinct().filter(FileRecord.mime_type.isnot(None)).all()
            mime_types = [mt[0] for mt in raw if mt[0]]
            cache_set("mime_types", mime_types, ttl=120)

        # Debug output
        logger.info(f"Retrieved {len(files_with_status)} files from database (page {page}/{total_pages})")

        return templates.TemplateResponse(
            "files.html",
            {
                "trash_days": retention_days(),
                "request": request,
                "files": files_with_status,
                "pagination": {
                    "page": page,
                    "per_page": per_page,
                    "total": total_items,
                    "pages": total_pages,
                },
                "sort_by": sort_by,
                "sort_order": sort_order,
                "search": search or "",
                "mime_type": mime_type or "",
                "status": status or "",
                "date_from": date_from or "",
                "date_to": date_to or "",
                "storage_provider": storage_provider or "",
                "tags": tags or "",
                "ocr_quality": ocr_quality or "",
                "ocr_quality_threshold": settings.text_quality_threshold,
                "mime_types": mime_types,
                "active_filters": _active_filter_chips(current_params),
                "fulltext_enabled": feature_availability().search,
                "upload_concurrency": settings.upload_concurrency,
                "upload_queue_owner": hashlib.sha256(
                    (get_current_owner_id(request) or "single-user").encode(), usedforsecurity=False
                ).hexdigest(),
                "upload_max_file_size": settings.max_upload_size,
                "upload_queue_delay_ms": settings.upload_queue_delay_ms,
                "upload_enable_deduplication": settings.enable_deduplication,
                "open_split_proposals": count_open_split_proposals(db, request),
                "open_merge_proposals": count_open_merge_proposals(db, request),
                "multi_user_enabled": settings.multi_user_enabled,
            },
        )
    except Exception as e:
        # Log any errors
        logger.error(f"Error retrieving files: {str(e)}")
        # Return error message to template
        return templates.TemplateResponse(
            "files.html",
            {
                "trash_days": retention_days(),
                "request": request,
                "files": [],
                "pagination": {"page": 1, "per_page": per_page, "total": 0, "pages": 0},
                "error": str(e),
                "fulltext_enabled": feature_availability().search,
                "upload_concurrency": settings.upload_concurrency,
                "upload_queue_owner": hashlib.sha256(
                    (get_current_owner_id(request) or "single-user").encode(), usedforsecurity=False
                ).hexdigest(),
                "upload_max_file_size": settings.max_upload_size,
                "upload_queue_delay_ms": settings.upload_queue_delay_ms,
                "upload_enable_deduplication": settings.enable_deduplication,
            },
        )


def _cloud_ocr_available(db: Session, file_id: int, owner_id: str | None) -> bool:
    """Offer forced cloud OCR only where an enabled provider can process this document."""
    from app.config import settings
    from app.utils.ai_consent import ai_enabled_for_file
    from app.utils.data_processors import own_ocr_entry

    if not ai_enabled_for_file(file_id, db=db):
        return False
    providers = {name.strip().lower() for name in settings.ocr_providers.split(",")}
    return bool(
        ("azure" in providers and settings.azure_ai_key and settings.azure_endpoint)
        or ("mistral" in providers and settings.mistral_api_key)
        or ("google_docai" in providers and settings.google_docai_project_id and settings.google_docai_processor_id)
        or ("aws_textract" in providers and settings.aws_access_key_id and settings.aws_secret_access_key)
        or own_ocr_entry(owner_id, db=db)
    )


@router.get("/files/{file_id}")
@require_login
def file_summary_page(request: Request, file_id: int, db: Session = Depends(get_db)):
    """
    Return the file summary page — a concise overview with links to detail, processing, and annotations views.
    """
    page_in_new_interface = next_letter_page(request, file_id, db)
    if page_in_new_interface is not None:
        return page_in_new_interface

    try:
        import json
        import os

        from app.models import FileRecord

        file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()

        if not file_record:
            return templates.TemplateResponse(
                "file_summary.html",
                {"request": request, "file": None},
                status_code=404,
            )

        from app.config import settings

        workdir = os.path.realpath(settings.workdir)

        def _safe_exists(path: str | None) -> bool:
            """Return True only when *path* exists and resides within workdir."""
            if not path:
                return False
            resolved = os.path.realpath(path)
            try:
                common = os.path.commonpath([resolved, workdir])
            except ValueError:
                return False
            return common == workdir and os.path.exists(resolved)

        original_file_exists = _safe_exists(file_record.original_file_path)
        processed_file_exists = _safe_exists(file_record.processed_file_path)

        # Load AI metadata — JSON sidecar file first, then DB column
        gpt_metadata = None
        if file_record.processed_file_path:
            metadata_path = os.path.splitext(os.path.realpath(file_record.processed_file_path))[0] + ".json"
            if _safe_exists(metadata_path):
                try:
                    with open(metadata_path, "r", encoding="utf-8") as f:
                        gpt_metadata = json.load(f)
                except Exception as e:
                    logger.warning(f"Failed to load metadata sidecar for file {file_id}: {e}")

        if gpt_metadata is None and file_record.ai_metadata:
            try:
                gpt_metadata = json.loads(file_record.ai_metadata)
            except Exception as e:
                logger.warning(f"Failed to parse ai_metadata for file {file_id}: {e}")

        # Match the edit form on the detail page when extraction only dated the filename.
        if isinstance(gpt_metadata, dict) and isinstance(gpt_metadata.get("filename"), str):
            if not gpt_metadata.get("date"):
                gpt_metadata["date"] = filename_date(gpt_metadata["filename"])

        from app.services.document_history import history_of
        from app.services.paper_originals import known_places, paper_of
        from app.utils.arrival_stamp import stamp_of
        from app.utils.document_summary import label_destinations
        from app.utils.paper_keep import hint_for

        failure = failure_for_file(db, file_id)
        status = get_files_processing_status(db, [file_id])[file_id]
        failed_destinations = [dest for dest in status["destinations"] if dest["status"] == "failure"]
        pipeline_info = _resolve_pipeline(db, file_record)
        owner_ctx = _resolve_owner_context(request, file_record, db)
        can_edit = owner_ctx["current_user_role"] in {"owner", "editor"}
        scan_archive_available = False
        if owner_ctx["current_user_role"] == "owner" and file_record.scan_archive_path:
            from app.utils.scan_archive import archive_download_path

            scan_archive_available = archive_download_path(file_record, get_current_owner_id(request)) is not None
        pdf_protection = None
        if (
            failure
            and failure["cause"] == CAUSE_PASSWORD
            and owner_ctx["current_user_role"] == "owner"
            and not (file_record.original_file_path or "").endswith(".unlocked.pdf")
        ):
            from app.models import ProcessingLog
            from app.utils.pdf_security import protection_summary

            # Never run a PDF parser in a page request. Only the most recent
            # password failure for this already owner-scoped file is relevant.
            code = (
                db.query(ProcessingLog.detail)
                .filter_by(file_id=file_record.id, step_name="pdf_protection")
                .order_by(ProcessingLog.id.desc())
                .limit(1)
                .scalar()
            )
            pdf_protection = protection_summary(code)

        return templates.TemplateResponse(
            "file_summary.html",
            {
                "request": request,
                "file": file_record,
                "gpt_metadata": gpt_metadata,
                "completeness": completeness_detail(file_record),
                "signatures": report_of(file_record),
                "pdf_damage": damage_of(db, file_record),
                "original_file_exists": original_file_exists,
                "processed_file_exists": processed_file_exists,
                "scan_archive_available": scan_archive_available,
                "mail_available": _mail_available(db, request, file_id),
                "paper": paper_of(db, file_id),
                "paper_places": known_places(db, request) if can_edit else [],
                "paper_keep": hint_for(db, file_record),
                "arrival_stamp": stamp_of(db, file_record),
                "history": history_of(
                    db, file_record, get_current_owner_id(request), detect_language(request), can_edit=can_edit
                ),
                "failure": failure,
                "failure_reason": reason_texts(db, {file_id: failure}, detect_language(request)).get(file_id)
                if failure
                else None,
                "pdf_protection": pdf_protection,
                "status": status,
                "failed_destinations": label_destinations(
                    db,
                    file_record,
                    failed_destinations,
                    viewer_id=get_current_owner_id(request),
                    locale=detect_language(request),
                )
                if failed_destinations
                else [],
                "can_edit": can_edit,
                "ai_quality": quality_info(db, [file_record]),
                "allow_file_delete": settings.allow_file_delete and not file_record.legal_hold,
                "cloud_ocr_available": can_edit and _cloud_ocr_available(db, file_id, file_record.owner_id),
                "pipeline_info": pipeline_info,
                **owner_ctx,
            },
        )
    except Exception as exc:
        logger.error("Error retrieving file summary %s (%s)", file_id, type(exc).__name__)
        return templates.TemplateResponse(
            "file_summary.html", {"request": request, "file": None, "error": True}, status_code=500
        )


def _mail_available(db: Session, request: Request, file_id: int) -> bool:
    """Whether the current user can download the mail the document arrived with (#1557)."""
    from app.services.inbound_mail import mail_of_document
    from app.utils.user_scope import get_current_owner_id

    return mail_of_document(db, file_id, get_current_owner_id(request)) is not None


@router.get("/files/{file_id}/detail")
@require_login
def file_view_page(request: Request, file_id: int, db: Session = Depends(get_db)):
    """
    Return the document detail page — document-centric view with metadata, preview, and extracted text.
    """
    try:
        import json
        import os

        from app.models import FileRecord

        file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()

        if not file_record:
            return templates.TemplateResponse(
                "file_view.html",
                {"request": request, "file": None, "error": translate("metadata.not_found", detect_language(request))},
            )

        from app.config import settings

        # Resolve the expected base directory to guard against path traversal in DB values.
        workdir = os.path.realpath(settings.workdir)

        def _safe_exists(path: str | None) -> bool:
            """Return True only when *path* exists and resides within workdir."""
            if not path:
                return False
            resolved = os.path.realpath(path)
            try:
                common = os.path.commonpath([resolved, workdir])
            except ValueError:
                return False
            return common == workdir and os.path.exists(resolved)

        # Check whether the backing files exist on disk
        original_file_exists = _safe_exists(file_record.original_file_path)
        processed_file_exists = _safe_exists(file_record.processed_file_path)

        # Load AI metadata — JSON sidecar file first, then DB column
        gpt_metadata = None
        if file_record.processed_file_path:
            metadata_path = os.path.splitext(os.path.realpath(file_record.processed_file_path))[0] + ".json"
            if _safe_exists(metadata_path):
                try:
                    with open(metadata_path, "r", encoding="utf-8") as f:
                        gpt_metadata = json.load(f)
                except Exception as e:
                    logger.warning(f"Failed to load metadata sidecar for file {file_id}: {e}")

        if gpt_metadata is None and file_record.ai_metadata:
            try:
                gpt_metadata = json.loads(file_record.ai_metadata)
            except Exception as e:
                logger.warning(f"Failed to parse ai_metadata for file {file_id}: {e}")

        # Extraction normally encodes the date in the filename. A manual date
        # takes precedence without changing a separately chosen filename.
        if isinstance(gpt_metadata, dict) and isinstance(gpt_metadata.get("filename"), str):
            if not gpt_metadata.get("date"):
                gpt_metadata["date"] = filename_date(gpt_metadata["filename"])

        # Resolve the pipeline assigned to this file (explicit or inferred default)
        pipeline_info = _resolve_pipeline(db, file_record)

        # Quick processing status (no logs needed)
        try:
            from app.utils.step_manager import get_step_summary as _get_step_summary

            step_summary = _get_step_summary(
                db, file_id, pipeline_steps=pipeline_info["steps"] if pipeline_info else None
            )
        except Exception:
            step_summary = None

        owner_ctx = _resolve_owner_context(request, file_record, db)

        return templates.TemplateResponse(
            "file_view.html",
            {
                "request": request,
                "file": file_record,
                "gpt_metadata": gpt_metadata,
                "signatures": report_of(file_record),
                "pdf_damage": damage_of(db, file_record),
                "original_file_exists": original_file_exists,
                "processed_file_exists": processed_file_exists,
                "step_summary": step_summary,
                "mail_available": _mail_available(db, request, file_id),
                "pipeline_info": pipeline_info,
                **owner_ctx,
            },
        )
    except Exception as e:
        logger.error(f"Error retrieving file view {file_id}: {str(e)}")
        return templates.TemplateResponse("file_view.html", {"request": request, "file": None, "error": str(e)})


def _settle_finished_summary(
    step_summary: dict | None, processed_file_exists: bool, *, dispatched: bool = False
) -> None:
    """Treat steps that were never recorded as done once the document is finished.

    A plain PDF never records the early steps (record, conversion, duplicate check), and imported or migrated
    documents have no status rows for them. Those would keep the page on "pending" forever.

    Args:
        step_summary: Step counts of the document; changed in place.
        processed_file_exists: Whether the finished file is on disk.
        dispatched: Whether the last mandatory step succeeded. Without destinations there are no uploads that
            could show that the document is finished.
    """
    if not step_summary or not processed_file_exists:
        return
    main, uploads = step_summary["main"], step_summary["uploads"]
    if main["failure"] or main["in_progress"] or uploads["failure"] or uploads["in_progress"] or uploads["queued"]:
        return
    if not uploads["success"] and not dispatched:
        return
    main["success"] += main["queued"]
    main["queued"] = 0
    step_summary["total_main_steps"] = max(step_summary.get("total_main_steps", 0), main["success"] + main["skipped"])


def _only_ai_skipped(db: Session, file_id: int) -> bool:
    """Return whether nothing but AI steps was skipped and no AI is set up, so the document lacks nothing."""
    from app.models import FileProcessingStep
    from app.utils.ai_provider import is_ai_provider_configured

    if is_ai_provider_configured():
        return False
    rows = db.query(FileProcessingStep.step_name).filter(
        FileProcessingStep.file_id == file_id, FileProcessingStep.status == "skipped"
    )
    return {normalize_stage_name(row.step_name) for row in rows} <= {"extract_metadata_with_gpt", "compute_embedding"}


@router.get("/files/{file_id}/process")
@require_login
def file_detail_page(request: Request, file_id: int, db: Session = Depends(get_db)):
    """
    Return the file processing page showing processing history and pipeline information.
    """
    try:
        import json
        import os

        from app.models import FileProcessingStep, FileRecord, ProcessingLog
        from app.utils.delivery_status import TERMINAL_STEP

        # Find the file record
        file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()

        if not file_record:
            return templates.TemplateResponse(
                "file_detail.html",
                {"request": request, "file": None, "error": translate("metadata.not_found", detect_language(request))},
            )

        # Get processing logs
        logs = (
            visible_processing_logs(db, request)
            .filter(ProcessingLog.file_id == file_id)
            .order_by(ProcessingLog.timestamp.asc())
            .all()
        )

        # Check if original file exists (use persisted path from database)
        original_file_exists = False
        if file_record.original_file_path and os.path.exists(file_record.original_file_path):
            original_file_exists = True

        # Check if processed file exists (use persisted path from database)
        processed_file_exists = False
        if file_record.processed_file_path and os.path.exists(file_record.processed_file_path):
            processed_file_exists = True

        # Load metadata from JSON file if it exists
        gpt_metadata = None
        if file_record.processed_file_path:
            # Metadata JSON file is stored alongside the processed PDF
            metadata_path = os.path.splitext(file_record.processed_file_path)[0] + ".json"
            if os.path.exists(metadata_path):
                try:
                    with open(metadata_path, "r", encoding="utf-8") as f:
                        gpt_metadata = json.load(f)
                        logger.debug(f"Loaded GPT metadata from {metadata_path}")
                except Exception as e:
                    logger.warning(f"Failed to load metadata from {metadata_path}: {e}")

        # Resolve the pipeline assigned to this file (explicit or inferred default)
        pipeline_info = _resolve_pipeline(db, file_record)

        # Resolve active personal destinations for safe, human-readable branch labels.
        destination_labels = {}
        if file_record.owner_id:
            from app.models import IntegrationDirection, UserIntegration

            integrations = (
                db.query(UserIntegration)
                .filter(
                    UserIntegration.owner_id == file_record.owner_id,
                    UserIntegration.direction == IntegrationDirection.DESTINATION,
                    UserIntegration.is_active.is_(True),
                )
                .all()
            )
            destination_labels = {
                f"upload_to_user_integration_{integration.id}": integration.name or integration.integration_type
                for integration in integrations
            }

        # Compute processing flow for visualization — filter to pipeline steps when available
        flow_data = _compute_processing_flow(
            logs,
            pipeline_steps=pipeline_info["steps"] if pipeline_info else None,
            destination_labels=destination_labels,
            locale=detect_language(request),
        )

        from app.utils.pdf_security import ENCRYPTED_PDF_ERROR_CODE

        encrypted_pdf_password_required = not (file_record.original_file_path or "").endswith(".unlocked.pdf") and any(
            log.detail == ENCRYPTED_PDF_ERROR_CODE for log in logs
        )

        # Compute step-aligned summary from status table (preferred) or fallback to logs
        try:
            from app.utils.step_manager import get_step_summary as get_step_summary_from_table

            step_summary = get_step_summary_from_table(
                db, file_id, pipeline_steps=pipeline_info["steps"] if pipeline_info else None
            )
        except Exception:
            # Fallback to log-based computation if status table not available
            step_summary = _compute_step_summary(logs, pipeline_steps=pipeline_info["steps"] if pipeline_info else None)

        dispatched = (
            db.query(FileProcessingStep.id)
            .filter(
                FileProcessingStep.file_id == file_id,
                FileProcessingStep.step_name == TERMINAL_STEP,
                FileProcessingStep.status == "success",
            )
            .first()
            is not None
        )
        _settle_finished_summary(step_summary, processed_file_exists, dispatched=dispatched)

        return templates.TemplateResponse(
            "file_detail.html",
            {
                "request": request,
                "file": file_record,
                "logs": logs,
                "original_file_exists": original_file_exists,
                "processed_file_exists": processed_file_exists,
                "gpt_metadata": gpt_metadata,
                "flow_data": flow_data,
                "step_summary": step_summary,
                "only_ai_skipped": _only_ai_skipped(db, file_id),
                "pipeline_info": pipeline_info,
                "encrypted_pdf_password_required": encrypted_pdf_password_required,
            },
        )
    except Exception as e:
        logger.error(f"Error retrieving file details: {str(e)}")
        return templates.TemplateResponse("file_detail.html", {"request": request, "file": None, "error": str(e)})


@router.get("/files/{file_id}/annotations", dependencies=[Depends(require_feature("comments_annotations"))])
@require_login
def file_annotations_page(request: Request, file_id: int, db: Session = Depends(get_db)):
    """
    Return the comments & annotations page for a file.
    """
    try:
        import os

        from app.models import FileRecord

        file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()

        if not file_record:
            return templates.TemplateResponse(
                "file_annotations.html",
                {"request": request, "file": None, "error": translate("metadata.not_found", detect_language(request))},
            )

        from app.config import settings

        workdir = os.path.realpath(settings.workdir)

        def _safe_exists(path: str | None) -> bool:
            """Return True only when *path* exists and resides within workdir."""
            if not path:
                return False
            resolved = os.path.realpath(path)
            try:
                common = os.path.commonpath([resolved, workdir])
            except ValueError:
                return False
            return common == workdir and os.path.exists(resolved)

        original_file_exists = _safe_exists(file_record.original_file_path)
        processed_file_exists = _safe_exists(file_record.processed_file_path)

        # Determine whether the file is a PDF (for EmbedPDF viewer)
        mime = file_record.mime_type or ""
        is_pdf = mime == "application/pdf" or (file_record.original_filename or "").lower().endswith(".pdf")

        # Determine the current user's role on this file (and owner display info)
        owner_ctx = _resolve_owner_context(request, file_record, db)

        return templates.TemplateResponse(
            "file_annotations.html",
            {
                "request": request,
                "file": file_record,
                "original_file_exists": original_file_exists,
                "processed_file_exists": processed_file_exists,
                "is_pdf": is_pdf,
                **owner_ctx,
            },
        )
    except Exception as e:
        logger.error(f"Error retrieving annotations for file {file_id}: {str(e)}")
        return templates.TemplateResponse("file_annotations.html", {"request": request, "file": None, "error": str(e)})


@router.get("/files/{file_id}/comments", dependencies=[Depends(require_feature("comments_annotations"))])
@require_login
def file_comments_redirect(request: Request, file_id: int):
    """
    Redirect /files/{file_id}/comments to /files/{file_id}/annotations.
    """
    from starlette.responses import RedirectResponse

    return RedirectResponse(url=f"/files/{file_id}/annotations", status_code=302)


def _pipeline_selection_details(file_record, pipeline) -> dict[str, str | None]:
    """Return display metadata for why a processing profile was selected."""
    source = getattr(file_record, "pipeline_assignment_source", None)
    reason = getattr(file_record, "pipeline_assignment_reason", None)

    if source == "routing_rule":
        rule = re.search(r"rule '(.+)' on ", reason or "")
        return {
            "selection_rule": rule.group(1) if rule else None,
            "selection_source": source,
            "selection": "rule",
            "selection_label": "Routing Rule",
            "selection_reason": reason or "Processing profile was selected by a routing rule",
        }
    if source == "manual" or file_record.pipeline_id:
        return {
            "selection_source": source or "manual",
            "selection": "manual",
            "selection_label": "Manual",
            "selection_reason": reason or "Processing profile was manually assigned to this file",
        }

    if pipeline.owner_id is None:
        return {
            "selection_source": source or "system_default",
            "selection": "system",
            "selection_label": "System Default",
            "selection_reason": reason or "No file profile matched; using the system default profile",
        }

    return {
        "selection_source": source or "user_default",
        "selection": "user",
        "selection_label": "User Default",
        "selection_reason": reason or "No file profile matched; using the owner's default profile",
    }


def _resolve_pipeline(db: Session, file_record) -> dict | None:
    """Resolve the pipeline information for a file.

    Resolution order mirrors document processing:

    1. Explicit file pipeline assignment.
    2. Owner default pipeline.
    3. Active system-default pipeline (``owner_id IS NULL``, ``is_default=True``).

    Returns a dict with keys:
        id, name, description, is_default, is_system, is_explicit, steps,
        selection_source, selection_label, selection_reason
    or ``None`` when no pipeline exists in the database.
    """
    from app.models import Pipeline, PipelineStep

    pipeline = None
    if file_record.pipeline_id:
        pipeline = db.query(Pipeline).filter(Pipeline.id == file_record.pipeline_id).first()

    if pipeline is None and file_record.owner_id:
        pipeline = (
            db.query(Pipeline)
            .filter(
                Pipeline.owner_id == file_record.owner_id,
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
        return None

    from app.utils.workflow_plan import load_workflow_plan

    execution_plan = load_workflow_plan(file_record)
    if execution_plan and execution_plan.get("pipeline_id") == pipeline.id:
        steps = [
            SimpleNamespace(
                step_type=step["step_type"],
                label=step.get("label"),
                position=step.get("position", 0),
                config=json.dumps(step.get("config", {})),
                enabled=True,
            )
            for step in execution_plan["steps"]
        ]
    else:
        steps = (
            db.query(PipelineStep).filter(PipelineStep.pipeline_id == pipeline.id).order_by(PipelineStep.position).all()
        )
    selection = _pipeline_selection_details(file_record, pipeline)

    return {
        "id": pipeline.id,
        "name": pipeline.name,
        "description": pipeline.description,
        "is_default": pipeline.is_default,
        "is_system": pipeline.owner_id is None,
        # True when the file has a pipeline explicitly assigned (not inferred default)
        "is_explicit": bool(file_record.pipeline_id),
        "steps": steps,
        "execution_plan": execution_plan,
        **selection,
    }


def _compute_processing_flow(logs, pipeline_steps=None, destination_labels=None, locale=None):
    """
    Compute the processing flow structure from logs for visualization.

    Returns a structured representation of the processing pipeline with branches.
    Detects upload sub-tasks and organizes them as branches under the parent upload stage.

    Args:
        logs: list of ProcessingLog objects (ordered by timestamp asc)
        pipeline_steps: optional list of PipelineStep objects for the assigned pipeline.
            When provided, the set of stages shown is filtered to only those that
            correspond to the pipeline's enabled steps (plus bookkeeping stages like
            ``create_file_record`` and any stage that actually ran in the logs).
        destination_labels: optional mapping of user-integration upload task
            names to safe display labels, populated by the owning file view.
    """
    from app.utils.pdf_security import ENCRYPTED_PDF_ERROR_CODE

    def stage_label(key: str) -> str:
        return translate(f"file_processing.stage_{key}", locale)

    # Define the full catalogue of main processing stages
    stages = {
        "convert_to_pdf": {
            "label": stage_label("convert_to_pdf"),
            "next": ["check_for_duplicates", "create_file_record"],
        },
        "check_for_duplicates": {"label": stage_label("check_for_duplicates"), "next": ["create_file_record"]},
        "create_file_record": {"label": stage_label("create_file_record"), "next": ["check_text"]},
        "check_text": {
            "label": stage_label("check_text"),
            "next": ["extract_text", "clean_scan", "process_with_ocr"],
        },
        "extract_text": {"label": stage_label("extract_text"), "next": ["extract_metadata_with_gpt"]},
        "clean_scan": {"label": translate("scan_cleanup.label", locale), "next": ["process_with_ocr"]},
        "process_with_ocr": {
            "label": stage_label("process_with_ocr"),
            "next": ["extract_metadata_with_gpt"],
        },
        "repair_text": {"label": translate("text_repair.label", locale), "next": ["extract_metadata_with_gpt"]},
        "extract_metadata_with_gpt": {
            "label": stage_label("extract_metadata_with_gpt"),
            "next": ["embed_metadata_into_pdf"],
        },
        "embed_metadata_into_pdf": {
            "label": stage_label("embed_metadata_into_pdf"),
            "next": ["finalize_document_storage"],
        },
        "finalize_document_storage": {
            "label": stage_label("finalize_document_storage"),
            "next": ["send_to_all_destinations", "compute_embedding"],
        },
        "send_to_all_destinations": {
            "label": stage_label("send_to_all_destinations"),
            "next": [],
            "has_branches": True,
        },
        "compute_embedding": {"label": stage_label("compute_embedding"), "next": []},
    }

    # Filter out deduplication step if not enabled or if not showing it
    from app.config import settings

    if not settings.enable_deduplication or not settings.show_deduplication_step:
        stages.pop("check_for_duplicates", None)
        # Update the next pointer for create_file_record
        if "create_file_record" in stages:
            stages["create_file_record"]["next"] = ["check_text"]

    # When a pipeline is assigned, filter stages to only those relevant to the
    # pipeline's enabled steps plus always-show bookkeeping stages and any stage
    # that actually produced log entries (so nothing already-run is hidden).
    if pipeline_steps is not None:
        allowed = stage_keys_for_pipeline_steps(pipeline_steps) or set(_ALWAYS_SHOW_STAGES)
        # Pre-scan logs so we can also keep any stage that already ran
        ran_stages: set[str] = set()
        for log in logs:
            ran_stages.add(normalize_stage_name(log.step_name))
        allowed.update(ran_stages)
        stages = {k: v for k, v in stages.items() if k in allowed}

    # Define upload sub-tasks (branches)
    upload_tasks = {
        "upload_to_dropbox": "Dropbox",
        "upload_to_nextcloud": "Nextcloud",
        "upload_to_paperless": "Paperless-ngx",
        "upload_to_google_drive": "Google Drive",
        "upload_to_onedrive": "OneDrive",
        "upload_to_s3": "S3 Storage",
        "upload_to_s3_secondary": "S3 Secondary Storage",
        "upload_to_webdav": "WebDAV",
        "upload_to_ftp": "FTP Storage",
        "upload_to_sftp": "SFTP Storage",
        "upload_to_email": "Email",
        "upload_to_notion": "Notion",
        "upload_to_sharepoint": "SharePoint",
        "upload_to_icloud": "iCloud Drive",
        "queue_dropbox": "Dropbox",
        "queue_nextcloud": "Nextcloud",
        "queue_paperless": "Paperless-ngx",
        "queue_google_drive": "Google Drive",
        "queue_onedrive": "OneDrive",
        "queue_s3": "S3 Storage",
        "queue_s3_secondary": "S3 Secondary Storage",
        "queue_webdav": "WebDAV",
        "queue_ftp": "FTP Storage",
        "queue_sftp": "SFTP Storage",
        "queue_email": "Email",
        "queue_notion": "Notion",
        "queue_sharepoint": "SharePoint",
        "queue_icloud": "iCloud Drive",
    }

    # Create a map of step names to their log entries
    step_map = {}
    upload_branches = {}

    for log in logs:
        step_name = log.step_name

        # Keep newly-added destinations visible even before their friendly label
        # is added to the catalogue. This also covers per-user integration IDs.
        if step_name in upload_tasks or step_name.startswith(("upload_to_", "queue_")):
            # Extract the actual upload task name (remove queue_ prefix if present)
            upload_key = step_name.replace("queue_", "upload_to_")
            if upload_key not in upload_branches:
                upload_branches[upload_key] = []
            upload_branches[upload_key].append(
                {
                    "status": log.status,
                    "message": log.message,
                    "timestamp": log.timestamp,
                    "task_id": log.task_id,
                    "is_queue": log.step_name.startswith("queue_"),
                }
            )
        else:
            # Normalize legacy OCR step name for backward compatibility with old log entries
            step_name = normalize_stage_name(step_name)
            # Regular processing step
            if step_name not in step_map:
                step_map[step_name] = []
            step_map[step_name].append(
                {
                    "status": log.status,
                    "message": log.message,
                    "timestamp": log.timestamp,
                    "task_id": log.task_id,
                    "detail": getattr(log, "detail", None),
                }
            )

    # Build the flow structure
    flow = []
    for stage_key, stage_info in stages.items():
        stage_logs = step_map.get(stage_key, [])
        if stage_key in {"repair_text", "clean_scan"} and not stage_logs:
            continue

        # Determine overall status for this stage
        if stage_logs:
            latest_log = stage_logs[-1]
            status = latest_log["status"]
            message = latest_log["message"]
            timestamp = latest_log["timestamp"]
            task_id = latest_log["task_id"]
            detail = latest_log["detail"]
            if stage_key == "repair_text":
                reasons = {"replaced", "kept_old", "budget_exhausted", "page_limit", "size_limit", "save_failed"}
                key = message if message in reasons else "repair_failed"
                message = translate(f"text_repair.{key}", locale)
            if stage_key == "clean_scan":
                if status in ("success", "in_progress"):
                    message = translate(
                        "scan_cleanup.success" if status == "success" else "scan_cleanup.started", locale
                    )
                elif status == "skipped" and detail:
                    try:
                        reason = json.loads(detail)["reason"]
                        message = translate(f"scan_cleanup.{reason}", locale)
                    except (KeyError, TypeError, ValueError):
                        pass
        else:
            status = "not_run"
            message = None
            timestamp = None
            task_id = None
            detail = None

        requires_source_replacement = detail == ENCRYPTED_PDF_ERROR_CODE

        stage_data = {
            "key": stage_key,
            "label": stage_info["label"],
            "status": status,
            "message": message,
            "timestamp": timestamp,
            "task_id": task_id,
            "can_retry": status == "failure" and not requires_source_replacement,
            "requires_source_replacement": requires_source_replacement,
            "is_branch_parent": stage_info.get("has_branches", False),
        }

        # If this is the upload stage, add branches
        if stage_info.get("has_branches") and upload_branches:
            branches = []
            for upload_key, upload_logs in upload_branches.items():
                # Queue completion only means that a delivery task was handed
                # off. Keep a terminal delivery result visible, except when a
                # later queue record has a new dispatcher task id (a retry).
                terminal_indexes = [index for index, entry in enumerate(upload_logs) if not entry["is_queue"]]
                queue_indexes = [index for index, entry in enumerate(upload_logs) if entry["is_queue"]]
                if not terminal_indexes:
                    latest_upload = upload_logs[-1]
                else:
                    latest_terminal_index = terminal_indexes[-1]
                    latest_queue_index = queue_indexes[-1] if queue_indexes else -1
                    if latest_queue_index <= latest_terminal_index:
                        latest_upload = upload_logs[latest_terminal_index]
                    else:
                        latest_queue_id = upload_logs[latest_queue_index]["task_id"]
                        prior_queue_ids = {
                            entry["task_id"]
                            for entry in upload_logs[: latest_terminal_index + 1]
                            if entry["is_queue"] and entry["task_id"] is not None
                        }
                        is_new_attempt = latest_queue_id is not None and latest_queue_id not in prior_queue_ids
                        latest_upload = (
                            upload_logs[latest_queue_index] if is_new_attempt else upload_logs[latest_terminal_index]
                        )

                branch_status = latest_upload["status"]
                if latest_upload["is_queue"] and branch_status in {"success", "pending"}:
                    branch_status = "queued"
                branch_message = latest_upload["message"]
                if branch_status == "skipped":
                    branch_message = describe_skip(branch_message, locale) or branch_message
                upload_name = (destination_labels or {}).get(
                    upload_key,
                    upload_tasks.get(upload_key, upload_key.removeprefix("upload_to_").replace("_", " ").title()),
                )

                branches.append(
                    {
                        "key": upload_key,
                        "label": upload_name,
                        "status": branch_status,
                        "message": branch_message,
                        "timestamp": latest_upload["timestamp"],
                        "task_id": latest_upload["task_id"],
                        "can_retry": branch_status == "failure",
                    }
                )
            stage_data["branches"] = branches

        flow.append(stage_data)

    return flow


def _compute_step_summary(logs, pipeline_steps=None):
    """
    Compute a step-aligned summary from logs showing queued, success, and failure counts.

    Returns a dictionary with main step counts and upload branch counts.

    Note: This function is order-independent - it selects the latest status per step
    based on timestamp, regardless of input log ordering.
    """
    from app.config import settings

    # Count statuses for main processing steps (not uploads)
    expected_steps = stage_keys_for_pipeline_steps(pipeline_steps)
    main_steps = []
    if settings.enable_deduplication and settings.show_deduplication_step:
        main_steps.append("check_for_duplicates")
    main_steps.extend(
        [
            "create_file_record",
            "check_text",
            "extract_text",
            "process_with_ocr",
            "extract_metadata_with_gpt",
            "embed_metadata_into_pdf",
            "finalize_document_storage",
            "send_to_all_destinations",
        ]
    )
    if expected_steps is not None:
        main_steps = [step_name for step_name in main_steps if step_name in expected_steps]

    upload_prefixes = ["upload_to_", "queue_"]

    main_counts = {"queued": 0, "in_progress": 0, "success": 0, "failure": 0, "skipped": 0}
    upload_counts = {"queued": 0, "in_progress": 0, "success": 0, "failure": 0, "skipped": 0}

    # Track latest status for each step by comparing timestamps (order-independent)
    main_steps_seen = {}  # {step_name: (timestamp, status)}
    upload_tasks_seen = {}  # {step_name: (timestamp, status)}

    for log in logs:
        step_name = log.step_name
        status = log.status.lower()

        # Normalize status
        if status == "pending":
            status = "queued"

        step_name = normalize_stage_name(step_name)

        # Check if it's an upload task
        is_upload = any(step_name.startswith(prefix) for prefix in upload_prefixes)

        if is_upload:
            # Track latest status for each unique upload task by timestamp
            if step_name not in upload_tasks_seen or log.timestamp > upload_tasks_seen[step_name][0]:
                upload_tasks_seen[step_name] = (log.timestamp, status)
        elif step_name in main_steps:
            # Track latest status for main steps by timestamp
            if step_name not in main_steps_seen or log.timestamp > main_steps_seen[step_name][0]:
                main_steps_seen[step_name] = (log.timestamp, status)

    # Count main step statuses from latest status per step
    for _, task_status in main_steps_seen.values():
        if task_status in main_counts:
            main_counts[task_status] += 1

    if expected_steps is not None:
        for step_name in main_steps:
            if step_name not in main_steps_seen:
                main_counts["queued"] += 1

    # Count upload task statuses from latest status per task
    for _, task_status in upload_tasks_seen.values():
        if task_status in upload_counts:
            upload_counts[task_status] += 1

    return {
        "main": main_counts,
        "uploads": upload_counts,
        "total_main_steps": len(main_steps) if expected_steps is not None else len(main_steps_seen),
        "total_upload_tasks": len(upload_tasks_seen),
    }


@router.get("/files/{file_id}/preview/original")
@require_login
def preview_original_file(request: Request, file_id: int, db: Session = Depends(get_db)):
    """
    Serve the original pre-processing file with its actual media type.
    """
    import os

    from fastapi import status
    from fastapi.responses import FileResponse

    from app.models import FileRecord
    from app.utils.preview_media import safe_preview_media_type

    file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if not file_record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_FILE_NOT_FOUND)

    if not file_record.original_file_path or not os.path.exists(file_record.original_file_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Original file not found on disk")

    media_type = safe_preview_media_type(file_record.mime_type, file_record.original_file_path)

    return FileResponse(
        path=file_record.original_file_path,
        media_type=media_type,
        headers={
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/files/{file_id}/preview/processed")
@require_login
def preview_processed_file(request: Request, file_id: int, db: Session = Depends(get_db)):
    """
    Serve the processed (with embedded metadata) PDF file for preview
    """
    import os

    from fastapi import status
    from fastapi.responses import FileResponse

    from app.models import FileRecord

    file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if not file_record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_FILE_NOT_FOUND)

    if not file_record.processed_file_path or not os.path.exists(file_record.processed_file_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Processed file not found on disk")

    return FileResponse(
        path=file_record.processed_file_path,
        media_type="application/pdf",
        headers={"Content-Disposition": "inline"},
    )


@router.get("/files/{file_id}/text/original")
@require_login
def get_original_text(request: Request, file_id: int, db: Session = Depends(get_db)):
    """
    Extract and return text from the original PDF file on-demand
    """
    import os

    from fastapi import status
    from fastapi.responses import JSONResponse

    from app.models import FileRecord

    file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if not file_record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_FILE_NOT_FOUND)

    if not file_record.original_file_path or not os.path.exists(file_record.original_file_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Original file not found on disk")

    try:
        # Extract text from PDF using pypdf
        from pypdf import PdfReader

        reader = PdfReader(file_record.original_file_path)
        text = ""
        for page in reader.pages:
            text += page.extract_text() + "\n\n"

        if not text.strip():
            text = "(No text could be extracted from this PDF - it may be a scanned image without OCR)"

        return JSONResponse(content={"text": text.strip(), "page_count": len(reader.pages)})
    except Exception as e:
        logger.error(f"Error extracting text from original file {file_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to extract text: {str(e)}"
        )


@router.get("/files/{file_id}/text/processed")
@require_login
def get_processed_text(request: Request, file_id: int, db: Session = Depends(get_db)):
    """
    Extract and return text from the processed PDF file on-demand
    """
    import os

    from fastapi import status
    from fastapi.responses import JSONResponse

    from app.models import FileRecord

    file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if not file_record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_FILE_NOT_FOUND)

    if not file_record.processed_file_path or not os.path.exists(file_record.processed_file_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Processed file not found on disk")

    try:
        # Extract text from PDF using pypdf
        from pypdf import PdfReader

        reader = PdfReader(file_record.processed_file_path)
        text = ""
        for page in reader.pages:
            text += page.extract_text() + "\n\n"

        if not text.strip():
            text = "(No text could be extracted from this PDF - it may be a scanned image without OCR)"

        return JSONResponse(content={"text": text.strip(), "page_count": len(reader.pages)})
    except Exception as e:
        logger.error(f"Error extracting text from processed file {file_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to extract text: {str(e)}"
        )


@router.get("/files/{file_id}/text/default-language")
@require_login
def get_default_language_text(request: Request, file_id: int, db: Session = Depends(get_db)):
    """Return the persisted default-language translation for the file view."""
    from fastapi import status
    from fastapi.responses import JSONResponse

    from app.models import FileRecord

    file_record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if not file_record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_FILE_NOT_FOUND)

    if not file_record.default_language_text:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No default-language translation available",
        )

    return JSONResponse(
        content={
            "text": file_record.default_language_text,
            "language_code": file_record.default_language_code,
            "detected_language": file_record.detected_language,
        }
    )


@router.get("/duplicates")
@require_login
def duplicates_page(
    request: Request,
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=200),
):
    """Render the duplicate-document management page.

    Passes exact-duplicate group data (server-side) plus the configured
    near-duplicate threshold so the JS finder can pre-populate the form.
    """
    from app.models import FileRecord
    from app.utils.duplicate_scope import apply_duplicate_scope

    if page == 1:
        record_use("duplicates")
    try:
        # Find hashes that have at least one is_duplicate=True record
        dup_hashes_query = apply_duplicate_scope(
            db.query(FileRecord.filehash).filter(FileRecord.is_duplicate.is_(True)), request
        ).distinct()
        total_groups = dup_hashes_query.count()

        offset = (page - 1) * per_page
        dup_hashes = [row.filehash for row in dup_hashes_query.offset(offset).limit(per_page).all()]

        groups = []
        total_duplicate_files = 0

        for filehash in dup_hashes:
            original = (
                apply_duplicate_scope(db.query(FileRecord), request)
                .filter(FileRecord.filehash == filehash, FileRecord.is_duplicate.is_(False))
                .order_by(FileRecord.id.asc())
                .first()
            )
            duplicates = (
                apply_duplicate_scope(db.query(FileRecord), request)
                .filter(FileRecord.filehash == filehash, FileRecord.is_duplicate.is_(True))
                .order_by(FileRecord.id.asc())
                .all()
            )
            total_duplicate_files += len(duplicates)

            def _to_dict(f: FileRecord) -> dict:
                return {
                    "id": f.id,
                    "original_filename": f.original_filename,
                    "filehash": f.filehash,
                    "file_size": f.file_size,
                    "mime_type": f.mime_type,
                    "is_duplicate": f.is_duplicate,
                    "duplicate_of_id": f.duplicate_of_id,
                    "created_at": f.created_at.isoformat() if f.created_at else None,
                }

            groups.append(
                {
                    "filehash": filehash,
                    "original": _to_dict(original) if original else None,
                    "duplicates": [_to_dict(d) for d in duplicates],
                    "duplicate_count": len(duplicates),
                }
            )

        total_pages = max(1, (total_groups + per_page - 1) // per_page)

        return templates.TemplateResponse(
            "duplicates.html",
            {
                "request": request,
                "groups": groups,
                "total_groups": total_groups,
                "total_duplicate_files": total_duplicate_files,
                "pagination": {
                    "page": page,
                    "per_page": per_page,
                    "total": total_groups,
                    "pages": total_pages,
                },
                "near_duplicate_threshold": effective_near_duplicate_threshold(),
            },
        )
    except Exception as e:
        logger.error(f"Error rendering duplicates page: {e}")
        return templates.TemplateResponse(
            "duplicates.html",
            {
                "request": request,
                "groups": [],
                "total_groups": 0,
                "total_duplicate_files": 0,
                "pagination": {"page": 1, "per_page": per_page, "total": 0, "pages": 1},
                "near_duplicate_threshold": 0.85,
                "error": str(e),
            },
        )


@router.get("/similarity", include_in_schema=False)
def similarity_dashboard_moved(request: Request) -> RedirectResponse:
    """Redirect the former address of the similarity dashboard to ``/admin/similarity``."""
    return redirect_to_moved_page(request, "/admin/similarity")


@router.get("/admin/similarity")
@require_login
def similarity_dashboard_page(
    request: Request,
    db: Session = Depends(get_db),
):
    """Render the corpus-wide similarity dashboard (admin only, inside the admin layout).

    Passes the configured threshold and embedding coverage stats so the
    template can display them immediately while the JS fetches the actual
    pairs from the API asynchronously.
    """
    from app.auth import get_admin_user
    from app.models import FileRecord

    if not feature_availability().similarity:
        raise HTTPException(status_code=404)
    if get_admin_user(request) is None:
        logger.warning("Non-admin user attempted to access /admin/similarity")
        return RedirectResponse(url="/", status_code=302)

    try:
        accessible_files = apply_owner_filter(db.query(FileRecord), request)
        total_files = accessible_files.count()
        files_with_embedding = accessible_files.filter(
            FileRecord.embedding.isnot(None),
            FileRecord.embedding != "",
            signature_matches_condition(FileRecord.embedding_model),
        ).count()
        files_with_ocr = accessible_files.filter(FileRecord.ocr_text.isnot(None), FileRecord.ocr_text != "").count()

        return templates.TemplateResponse(
            "similarity_dashboard.html",
            {
                "request": request,
                "default_threshold": effective_near_duplicate_threshold(),
                "embedding_model": embedding_signature(),
                "total_files": total_files,
                "files_with_embedding": files_with_embedding,
                "files_with_ocr": files_with_ocr,
                "files_missing_embedding": files_with_ocr - files_with_embedding,
            },
        )
    except Exception as e:
        logger.error(f"Error rendering similarity dashboard: {e}")
        return templates.TemplateResponse(
            "similarity_dashboard.html",
            {
                "request": request,
                "default_threshold": 0.85,
                "embedding_model": "text-embedding-3-small",
                "total_files": 0,
                "files_with_embedding": 0,
                "files_with_ocr": 0,
                "files_missing_embedding": 0,
                "error": str(e),
            },
        )
