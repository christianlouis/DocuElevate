"""Data for the start page of a signed-in user (#1410).

Everything here is about the user's *own* documents and connections: what
needs their attention, what arrived recently and which setup steps are still
open.  Every ``FileRecord`` query goes through ``apply_owner_filter`` and, in
multi-user mode, is narrowed further to the user's own ``owner_id`` so that
documents shared by other people never show up as "yours".

The page stays cheap: a fixed number of indexed queries, no per-row queries
and no calls to external services.
"""

import json
import logging
from typing import Any

from fastapi import Request
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import (
    DocumentReviewItem,
    FileProcessingStep,
    FileRecord,
    IntegrationDirection,
    UserImapAccount,
    UserIntegration,
    UserProfile,
)
from app.utils.cache import cache_delete, cache_get, cache_set
from app.utils.delivery_status import PROCESSING_STATUS_STEPS, STATUS_DELIVERY_INCOMPLETE
from app.utils.document_summary import destination_label
from app.utils.file_status import get_files_processing_status
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)

RECENT_DOCUMENTS_LIMIT = 6
REVIEW_ITEMS_LIMIT = 3
CHECKLIST_STEPS: tuple[str, ...] = ("source", "destination", "upload", "result")
# Key inside ``UserProfile.onboarding_journey_state`` that holds the checklist state.
CHECKLIST_STATE_KEY = "start_checklist"

_KNOWN_STATUSES = {"pending", "processing", "completed", "failed", STATUS_DELIVERY_INCOMPLETE, "duplicate"}
_PAUSE_REASONS = {"quota", "auth", "unreachable"}


def own_files(query: Query, request: Request, owner_id: str | None) -> Query:
    """Limit a ``FileRecord`` query to the documents the current user owns.

    Args:
        query: A query that selects from ``FileRecord``.
        request: The current request.
        owner_id: The result of ``get_current_owner_id(request)``.

    Returns:
        The query, scoped through ``apply_owner_filter`` and, in multi-user
        mode, to ``owner_id`` itself.
    """
    query = apply_owner_filter(query, request)
    if settings.multi_user_enabled:
        query = query.filter(FileRecord.owner_id == owner_id)
    return query


def load_checklist_state(profile: UserProfile | None) -> dict[str, bool]:
    """Return ``{"dismissed", "result_viewed"}`` from the profile's journey state."""
    state: Any = {}
    if profile is not None and profile.onboarding_journey_state:
        try:
            journey = json.loads(profile.onboarding_journey_state)
            if isinstance(journey, dict):
                state = journey.get(CHECKLIST_STATE_KEY) or {}
        except (TypeError, ValueError):
            state = {}
    if not isinstance(state, dict):
        state = {}
    return {"dismissed": state.get("dismissed") is True, "result_viewed": state.get("result_viewed") is True}


def _own_integrations(db: Session, owner_id: str | None) -> list[Any]:
    """Return the user's sources and destinations (one query, no credentials)."""
    if not owner_id:
        return []
    return (
        db.query(
            UserIntegration.id,
            UserIntegration.direction,
            UserIntegration.integration_type,
            UserIntegration.name,
            UserIntegration.paused_at,
            UserIntegration.paused_reason,
        )
        .filter(UserIntegration.owner_id == owner_id)
        .order_by(UserIntegration.id)
        .all()
    )


def _attention_key(owner_id: str | None) -> str:
    """Keep anonymous, single-user and multi-user counts distinct even across config changes."""
    scope = (settings.multi_user_enabled, settings.enable_deduplication, owner_id)
    return f"start:attention:{json.dumps(scope)}"


def invalidate_attention_counts(owner_id: str | None) -> None:
    """Forget the owner's cached totals after a successful work-list action."""
    cache_delete(_attention_key(owner_id))


def attention_counts(db: Session, request: Request, owner_id: str | None) -> dict[str, int]:
    """Count failed and undelivered documents in one query, matching apply_status_filter."""
    key = _attention_key(owner_id)
    cached = cache_get(key)
    if cached is not None:
        return cached

    steps = set(PROCESSING_STATUS_STEPS)
    if settings.enable_deduplication:
        steps.add("check_for_duplicates")
    processing = FileProcessingStep.step_name.in_(steps)
    delivery = FileProcessingStep.step_name.startswith("upload_to_", autoescape=True)
    failure = FileProcessingStep.status == "failure"
    running = FileProcessingStep.status == "in_progress"

    # A processing failure takes precedence, even on a duplicate or a file still running.
    # Only failed deliveries exclude duplicates, and only real steps can block them.
    files = own_files(
        db.query(
            FileProcessingStep.file_id,
            func.max(case((processing & failure, 1), else_=0)).label("has_processing_failure"),
            func.max(case((delivery & failure & FileRecord.is_duplicate.is_(False), 1), else_=0)).label(
                "has_delivery_failure"
            ),
            func.max(case((running, 1), else_=0)).label("has_in_progress"),
        )
        .select_from(FileProcessingStep)
        .join(FileRecord, FileRecord.id == FileProcessingStep.file_id)
        .filter(FileProcessingStep.status.in_(("failure", "in_progress")), or_(processing, delivery))
        .filter(FileRecord.superseded_by_id.is_(None))
        .group_by(FileProcessingStep.file_id),
        request,
        owner_id,
    ).subquery()
    undelivered = (
        (files.c.has_delivery_failure == 1) & (files.c.has_processing_failure == 0) & (files.c.has_in_progress == 0)
    )
    failed, incomplete = db.query(func.sum(files.c.has_processing_failure), func.count(case((undelivered, 1)))).one()
    counts = {"failed": int(failed or 0), STATUS_DELIVERY_INCOMPLETE: int(incomplete)}
    cache_set(key, counts, ttl=30)
    return counts


def _pending_review_query(db: Session, request: Request, owner_id: str | None) -> Query:
    """Pending review items of the owner's own documents."""
    return own_files(
        db.query(
            DocumentReviewItem.id,
            DocumentReviewItem.confidence_score,
            FileRecord.id.label("file_id"),
            FileRecord.document_title,
            FileRecord.original_filename,
        ).join(FileRecord, DocumentReviewItem.file_id == FileRecord.id),
        request,
        owner_id,
    ).filter(DocumentReviewItem.status == "pending")


def pending_review_count(db: Session, request: Request, owner_id: str | None) -> int:
    """Count the owner's pending reviews, exactly as the start page does."""
    return int(
        _pending_review_query(db, request, owner_id).with_entities(func.count(DocumentReviewItem.id)).scalar() or 0
    )


def _attention(db: Session, request: Request, owner_id: str | None, integrations: list[Any]) -> dict[str, Any]:
    """Collect what waits for the user: failures, reviews and paused destinations."""
    counts = attention_counts(db, request, owner_id)

    review_query = _pending_review_query(db, request, owner_id)
    review_count = review_query.with_entities(func.count(DocumentReviewItem.id)).scalar() or 0
    review_items = []
    if review_count:
        rows = review_query.order_by(DocumentReviewItem.created_at.desc(), DocumentReviewItem.id.desc())
        review_items = [
            {
                "id": row.id,
                "file_id": row.file_id,
                "name": row.document_title or row.original_filename or f"#{row.file_id}",
                "confidence": row.confidence_score,
            }
            for row in rows.limit(REVIEW_ITEMS_LIMIT).all()
        ]

    paused = [
        {
            "id": row.id,
            "name": row.name or row.integration_type,
            "reason": row.paused_reason if row.paused_reason in _PAUSE_REASONS else "other",
        }
        for row in integrations
        if row.direction == IntegrationDirection.DESTINATION and row.paused_at is not None
    ]
    return {
        **counts,
        "review_count": int(review_count),
        "review_items": review_items,
        "paused_destinations": paused,
        "total": sum(counts.values()) + int(review_count) + len(paused),
    }


def _recent_documents(
    db: Session, request: Request, owner_id: str | None, integrations: list[Any]
) -> list[dict[str, Any]]:
    """Return the user's newest documents with their status and where they were filed."""
    rows = (
        own_files(
            db.query(
                FileRecord.id,
                FileRecord.document_title,
                FileRecord.original_filename,
                FileRecord.created_at,
            ),
            request,
            owner_id,
        )
        .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
        .limit(RECENT_DOCUMENTS_LIMIT)
        .all()
    )
    if not rows:
        return []

    statuses = get_files_processing_status(db, [row.id for row in rows])
    own_destinations = {
        int(row.id): str(row.name or row.integration_type)
        for row in integrations
        if row.direction == IntegrationDirection.DESTINATION
    }
    documents = []
    for row in rows:
        status = statuses.get(row.id) or {}
        filed_at: list[str] = []
        unnamed = 0
        for dest in status.get("destinations") or []:
            if dest.get("status") != "success":
                continue
            label = destination_label(str(dest.get("destination") or ""), own_destinations)
            if label is None:
                unnamed += 1
            elif label not in filed_at:
                filed_at.append(label)
        state = status.get("status")
        documents.append(
            {
                "id": row.id,
                "name": row.document_title or row.original_filename or f"#{row.id}",
                "created_at": row.created_at,
                "status": state if state in _KNOWN_STATUSES else "pending",
                "filed_at": filed_at,
                "filed_elsewhere": unnamed,
            }
        )
    return documents


def _checklist(
    db: Session,
    owner_id: str | None,
    integrations: list[Any],
    state: dict[str, bool],
    has_documents: bool,
    newest_document_id: int | None,
    system_destinations: int,
) -> dict[str, Any]:
    """Build the setup checklist for a new account."""
    has_source = any(row.direction == IntegrationDirection.SOURCE for row in integrations)
    if not has_source and owner_id:
        has_source = (
            db.query(func.count(UserImapAccount.id)).filter(UserImapAccount.owner_id == owner_id).scalar() or 0
        ) > 0
    has_destination = any(row.direction == IntegrationDirection.DESTINATION for row in integrations)
    if not settings.multi_user_enabled and system_destinations > 0:
        # A single-user instance usually files to the destinations from the instance settings.
        has_destination = True

    done = {
        "source": has_source,
        "destination": has_destination,
        "upload": has_documents,
        "result": has_documents and state["result_viewed"],
    }
    hrefs = {
        "source": "/integrations",
        "destination": "/integrations",
        "upload": "/upload",
        "result": f"/files/{newest_document_id}" if newest_document_id else "/files",
    }
    steps = [{"key": key, "done": done[key], "href": hrefs[key]} for key in CHECKLIST_STEPS]
    done_count = sum(1 for step in steps if step["done"])
    return {
        "steps": steps,
        "done_count": done_count,
        "total": len(steps),
        "show": not state["dismissed"] and done_count < len(steps),
        # Without an account (authentication switched off) the browser remembers the state.
        "server_state": bool(owner_id),
    }


def _upcoming(db: Session, request: Request, owner_id: str | None) -> int:
    """Count open facts that are overdue or due soon; a failure here never breaks the start page."""
    from app.utils.upcoming import upcoming_count

    try:
        return upcoming_count(db, request, owner_id)
    except Exception:  # noqa: BLE001 - the tile is optional
        logger.warning("Could not count upcoming facts")
        return 0


def empty_start_page() -> dict[str, Any]:
    """Return the start page data used when the numbers cannot be read."""
    return {
        "attention": {
            "failed": 0,
            "delivery_incomplete": 0,
            "review_count": 0,
            "review_items": [],
            "paused_destinations": [],
            "total": 0,
        },
        "upcoming": 0,
        "recent": [],
        "checklist": {"steps": [], "done_count": 0, "total": 0, "show": False, "server_state": False},
    }


def build_start_page(
    db: Session,
    request: Request,
    owner_id: str | None,
    profile: UserProfile | None,
    document_count: int,
    system_destinations: int = 0,
) -> dict[str, Any]:
    """Collect the user's own attention items, recent documents and setup checklist.

    Args:
        db: Database session.
        request: The current request (used for owner scoping).
        owner_id: The result of ``get_current_owner_id(request)``; ``None``
            when authentication is switched off.
        profile: The user's profile row, if one exists.
        document_count: Number of documents the user owns.
        system_destinations: Number of destinations configured for the whole instance.

    Returns:
        ``{"attention", "recent", "checklist"}`` for ``index.html``.
    """
    integrations = _own_integrations(db, owner_id)
    recent = _recent_documents(db, request, owner_id, integrations) if document_count else []
    return {
        "attention": _attention(db, request, owner_id, integrations),
        "upcoming": _upcoming(db, request, owner_id),
        "recent": recent,
        "checklist": _checklist(
            db,
            owner_id,
            integrations,
            load_checklist_state(profile),
            document_count > 0,
            recent[0]["id"] if recent else None,
            system_destinations,
        ),
    }
