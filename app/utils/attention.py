"""Classify processing and delivery errors for document lists and detail pages."""

import re
from collections import defaultdict
from typing import Any

from fastapi import Request
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, IntegrationDirection, UserIntegration
from app.utils.ai_quality import quality_info
from app.utils.delivery_status import PROCESSING_STATUS_STEPS, STATUS_DELIVERY_INCOMPLETE
from app.utils.document_summary import destination_label
from app.utils.file_queries import apply_status_filter
from app.utils.pdf_security import (
    EMPTY_PDF_ERROR_CODE,
    EMPTY_PDF_MESSAGE,
    NOT_A_PDF_ERROR_CODE,
    NOT_A_PDF_MESSAGE,
    PAGE_TOO_LARGE_MESSAGE,
    XML_PDF_ERROR_CODE,
    XML_PDF_MESSAGE,
    ZIP_PDF_ERROR_CODE,
    ZIP_PDF_MESSAGE,
)
from app.utils.pdf_unlock import UNLOCKED_SUFFIX
from app.utils.start_page import own_files

FAILED_LIST_LIMIT = 500
DELIVERY_LIST_LIMIT = 500

CAUSE_PASSWORD = "password"
CAUSE_DAMAGED = "damaged"
CAUSE_WRONG_TYPE = "wrong_type"
CAUSE_TOO_COMPLEX = "too_complex"
CAUSE_MISSING_FILE = "missing_file"
CAUSE_OTHER = "other"

FAILURE_CAUSES = (CAUSE_PASSWORD, CAUSE_DAMAGED, CAUSE_WRONG_TYPE, CAUSE_TOO_COMPLEX, CAUSE_MISSING_FILE, CAUSE_OTHER)
# The destination was deleted or is no longer used, so sending again can never work.
CAUSE_GONE = "gone"
DELIVERY_CAUSES = ("too_large", "sign_in", "unreachable", CAUSE_OTHER, CAUSE_GONE)

_PROCESSING_MARKERS = {
    CAUSE_PASSWORD: ("password-protected", "requires a password", "password required", "encrypted_pdf"),
    CAUSE_TOO_COMPLEX: ("parser safety limit", "pdf_parser_limit", PAGE_TOO_LARGE_MESSAGE.casefold()),
    CAUSE_WRONG_TYPE: (
        ZIP_PDF_ERROR_CODE,
        XML_PDF_ERROR_CODE,
        NOT_A_PDF_ERROR_CODE,
        ZIP_PDF_MESSAGE.casefold(),
        NOT_A_PDF_MESSAGE.casefold(),
        XML_PDF_MESSAGE.casefold(),
        "zip_payload",
    ),
    CAUSE_DAMAGED: (
        "incomplete or malformed",
        "invalid_pdf_stream",
        EMPTY_PDF_ERROR_CODE,
        EMPTY_PDF_MESSAGE.casefold(),
        "html_or_xml_payload",
        "mime_wrapped_payload",
        "base64_encoded_pdf",
    ),
    CAUSE_MISSING_FILE: ("file not found", "no such file", "pdf_not_found"),
}
_DELIVERY_MARKERS = {
    "too_large": ("exceeds", "too large", "size limit", "upload limit", "413"),
    "sign_in": ("unauthorized", "401", "403", "invalid_grant", "token", "authentication", "credentials", "expired"),
    "unreachable": (
        "timed out",
        "timeout",
        "connection",
        "unreachable",
        "name or service not known",
        "dns",
        "refused",
        "502",
        "503",
        "504",
    ),
}


def find_cause(error_message: str | None, markers: dict[str, tuple[str, ...]]) -> str:
    """Return the first cause of *markers* with a phrase that occurs in the message."""
    message = (error_message or "").casefold()
    for cause, phrases in markers.items():
        # A status code must stand alone: "401" also occurs inside timestamps and document names.
        if any(
            re.search(rf"(?<![\w.-]){phrase}(?![\w-])", message) if phrase.isdecimal() else phrase in message
            for phrase in phrases
        ):
            return cause
    return CAUSE_OTHER


def classify_failure(error_message: str | None) -> str:
    """Return the processing cause for a PDF error message or error code."""
    return find_cause(error_message, _PROCESSING_MARKERS)


def classify_delivery_failure(error_message: str | None) -> str:
    """Return the delivery cause for a destination error."""
    return find_cause(error_message, _DELIVERY_MARKERS)


def short_delivery_error(error: str) -> str:
    """Return the provider's message on one short line, without the destination that the list already names."""
    text = re.sub(r"^Upload to \S+ '.*?' failed: ", "", " ".join(error.split()))
    return text if len(text) <= 200 else f"{text[:199]}…"


def build_delivery_list(db: Session, request: Request, owner_id: str | None) -> dict[str, Any]:
    """Group failed uploads for the owner's newest incompletely delivered documents."""
    own = own_files(
        db.query(
            FileRecord.id,
            FileRecord.original_filename,
            FileRecord.document_title,
            FileRecord.file_size,
            FileRecord.created_at,
        ),
        request,
        owner_id,
    )
    incomplete = apply_status_filter(own, db, STATUS_DELIVERY_INCOMPLETE)
    total = incomplete.count()
    files = incomplete.order_by(FileRecord.created_at.desc(), FileRecord.id.desc()).limit(DELIVERY_LIST_LIMIT).all()
    if not files:
        return {"total": total, "shown": 0, "destinations": []}

    integrations = {}
    if owner_id:
        rows = db.query(
            UserIntegration.id, UserIntegration.name, UserIntegration.integration_type, UserIntegration.paused_at
        ).filter_by(owner_id=owner_id, direction=IntegrationDirection.DESTINATION)
        integrations = {f"user_integration_{row.id}": row for row in rows}
    names = {row.id: row.name or row.integration_type for row in integrations.values()}
    steps = (
        db.query(FileProcessingStep.file_id, FileProcessingStep.step_name, FileProcessingStep.error_message)
        .filter(
            FileProcessingStep.file_id.in_([file.id for file in files]),
            FileProcessingStep.step_name.startswith("upload_to_", autoescape=True),
            FileProcessingStep.status == "failure",
        )
        .order_by(FileProcessingStep.step_name)
    )
    by_file = defaultdict(list)
    for step in steps:
        by_file[step.file_id].append(step)

    destinations: dict[str, dict[str, Any]] = {}
    for file in files:
        for step in by_file[file.id]:
            key = step.step_name.removeprefix("upload_to_")
            if key not in destinations:
                integration = integrations.get(key)
                destinations[key] = {
                    "key": step.step_name,
                    "label": destination_label(key, names),
                    "integration_id": integration.id if integration else None,
                    "paused": bool(integration and integration.paused_at),
                    "count": 0,
                    "causes": {},
                }
            destination = destinations[key]
            destination["count"] += 1
            # A stale personal step may contain another account's destination name in the provider error.
            error = (step.error_message or "") if destination["label"] else ""
            # With strict routing the uploads of an account only go to its own destinations.
            retired = bool(owner_id) and settings.strict_user_destination_routing and key not in integrations
            cause = CAUSE_GONE if retired or not destination["label"] else classify_delivery_failure(error)
            group = destination["causes"].setdefault(
                cause, {"cause": cause, "count": 0, "file_ids": [], "documents": []}
            )
            group["count"] += 1
            group["file_ids"].append(file.id)
            group["documents"].append(
                {
                    "id": file.id,
                    "name": file.document_title or file.original_filename or f"#{file.id}",
                    "file_size": file.file_size,
                    "created_at": file.created_at,
                    "error": error,
                }
            )
    for destination in destinations.values():
        groups = destination["causes"]
        destination["causes"] = [groups[cause] for cause in DELIVERY_CAUSES if cause in groups]
    return {"total": total, "shown": len(files), "destinations": list(destinations.values())}


def settle_deliveries_to(db: Session, integration_id: int, owner_id: str) -> int:
    """Skip the owner's failed deliveries to a destination that is being deleted. The caller commits."""
    own = db.query(FileRecord.id).filter(FileRecord.owner_id == owner_id)
    failed = db.query(FileProcessingStep).filter(
        FileProcessingStep.step_name.startswith("upload_to_", autoescape=True),
        FileProcessingStep.status == "failure",
        FileProcessingStep.file_id.in_(own),
    )
    target = failed.filter(FileProcessingStep.step_name == f"upload_to_user_integration_{integration_id}")
    file_ids = [step.file_id for step in target]
    target.update({"status": "skipped"}, synchronize_session=False)
    close_delivery_questions(db, file_ids, owner_id)
    return len(file_ids)


def close_delivery_questions(db: Session, file_ids: list[int], actor: str | None) -> None:
    """Close the question about each document that no storage refuses any more. The caller commits."""
    from app.utils.attention_items import KIND_DELIVERY, close_for_file

    db.flush()
    failed = db.query(FileProcessingStep.file_id).filter(
        FileProcessingStep.file_id.in_(file_ids),
        FileProcessingStep.step_name.startswith("upload_to_", autoescape=True),
        FileProcessingStep.status == "failure",
    )
    still_failed = {row.file_id for row in failed.distinct()}
    for file_id in file_ids:
        if file_id not in still_failed:
            close_for_file(db, KIND_DELIVERY, file_id, actor=actor, channel="web")


def failure_details(db: Session, file_ids: list[int]) -> dict[int, dict[str, str]]:
    """Return the newest specific failure, or newest fallback, for each already scoped file."""
    if not file_ids:
        return {}

    rows = (
        db.query(FileProcessingStep.file_id, FileProcessingStep.step_name, FileProcessingStep.error_message)
        .filter(
            FileProcessingStep.file_id.in_(file_ids),
            FileProcessingStep.status == "failure",
            ~FileProcessingStep.step_name.startswith("upload_to_", autoescape=True),
        )
        .order_by(FileProcessingStep.updated_at.desc(), FileProcessingStep.id.desc())
        .all()
    )
    details: dict[int, dict[str, str]] = {}
    for file_id, step_name, error_message in rows:
        current = details.get(file_id)
        if current and current["cause"] != CAUSE_OTHER:
            continue
        cause = classify_failure(error_message)
        # Side jobs such as the search index can fail too, but they are not why a document is stuck.
        by_side_job = current is not None and current["step"] not in PROCESSING_STATUS_STEPS
        if current is None or cause != CAUSE_OTHER or (by_side_job and step_name in PROCESSING_STATUS_STEPS):
            details[file_id] = {"step": step_name, "error": error_message or "", "cause": cause}
    return details


def failure_for_file(db: Session, file_id: int) -> dict[str, str] | None:
    """Return the processing failure for one already scoped file, if any."""
    return failure_details(db, [file_id]).get(file_id)


def build_failed_list(db: Session, request: Request, owner_id: str | None) -> dict[str, Any]:
    """Group the owner's newest failed documents by cause, folding copies within each cause."""
    own = own_files(
        db.query(
            FileRecord.id,
            FileRecord.original_filename,
            FileRecord.document_title,
            FileRecord.file_size,
            FileRecord.filehash,
            FileRecord.created_at,
            FileRecord.ai_quality_level,
            FileRecord.owner_id,
            FileRecord.tribe_id,
            FileRecord.source_integration_id,
            FileRecord.ai_source_locked,
        ),
        request,
        owner_id,
    )
    failed = apply_status_filter(own, db, "failed")
    total = failed.count()
    files = failed.order_by(FileRecord.created_at.desc(), FileRecord.id.desc()).limit(FAILED_LIST_LIMIT).all()
    details = failure_details(db, [file.id for file in files])
    groups: dict[str, dict[str, Any]] = {}
    seen: dict[tuple, dict[str, Any]] = {}
    for file in files:
        detail = details.get(file.id, {})
        cause = detail.get("cause", CAUSE_OTHER)
        if cause not in groups:
            groups[cause] = {
                "cause": cause,
                "count": 0,
                "file_ids": [],
                "can_retry": cause not in (CAUSE_PASSWORD, CAUSE_DAMAGED, CAUSE_WRONG_TYPE, CAUSE_MISSING_FILE),
                "documents": [],
            }
        group = groups[cause]
        group["count"] += 1
        group["file_ids"].append(file.id)
        # A missing hash and a missing name provide no evidence that two files are copies.
        name = file.original_filename or f"#{file.id}"
        key = (cause, file.filehash) if file.filehash else (cause, name.lower(), file.file_size)
        if key in seen:
            seen[key]["copies"].append(file.id)
            continue
        document: dict[str, Any] = {
            "id": file.id,
            "name": file.document_title or name,
            "original_filename": file.original_filename,
            "file_size": file.file_size,
            "created_at": file.created_at,
            "step": detail.get("step", ""),
            "error": detail.get("error", ""),
            "copies": [],
        }
        seen[key] = document
        group["documents"].append(document)
    return {
        "ai_quality": quality_info(db, files),
        "total": total,
        "shown": len(files),
        "groups": [groups[key] for key in FAILURE_CAUSES if key in groups],
    }


def list_locked_pdfs(db: Session, request: Request, owner_id: str | None) -> list[dict[str, Any]]:
    """Return every PDF of the owner that still waits for its password, newest first.

    Unlike :func:`build_failed_list` this has no limit that other failures could use up. A document leaves
    the list as soon as its unlocked copy is stored, even before the worker has processed it.
    """
    error = func.lower(FileProcessingStep.error_message)
    waiting = db.query(FileProcessingStep.file_id).filter(
        FileProcessingStep.status == "failure",
        or_(*(error.contains(marker, autoescape=True) for marker in _PROCESSING_MARKERS[CAUSE_PASSWORD])),
    )
    own = own_files(
        db.query(
            FileRecord.id,
            FileRecord.original_filename,
            FileRecord.document_title,
            FileRecord.file_size,
            FileRecord.created_at,
        ),
        request,
        owner_id,
    ).filter(
        FileRecord.id.in_(waiting),
        or_(
            FileRecord.original_file_path.is_(None),
            ~FileRecord.original_file_path.endswith(UNLOCKED_SUFFIX, autoescape=True),
        ),
    )
    files = apply_status_filter(own, db, "failed").order_by(FileRecord.created_at.desc(), FileRecord.id.desc()).all()
    # The newest specific failure decides, so a file that failed for another reason since then is left out.
    causes: dict[int, dict[str, str]] = {}
    for start in range(0, len(files), FAILED_LIST_LIMIT):
        causes.update(failure_details(db, [file.id for file in files[start : start + FAILED_LIST_LIMIT]]))
    return [
        {
            "id": file.id,
            "name": file.document_title or file.original_filename or f"#{file.id}",
            "file_size": file.file_size,
            "created_at": file.created_at,
        }
        for file in files
        if causes.get(file.id, {}).get("cause") == CAUSE_PASSWORD
    ]
