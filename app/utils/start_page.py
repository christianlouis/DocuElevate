"""Data for the start page of a signed-in user (#1410).

Everything here is about the user's *own* documents and connections: what
needs their attention and which setup steps are still open.  The task cards
built from these numbers are defined in ``app/views/start_tasks.py`` (#1623).  Every ``FileRecord`` query goes through ``apply_owner_filter`` and, in
multi-user mode, is narrowed further to the user's own ``owner_id`` so that
documents shared by other people never show up as "yours".

The page stays cheap: a fixed number of indexed queries, no per-row queries
and no calls to external services.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Request
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import (
    AttentionItem,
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
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)

CHECKLIST_STEPS: tuple[str, ...] = ("source", "destination", "upload", "result")
# Key inside ``UserProfile.onboarding_journey_state`` that holds the checklist state.
CHECKLIST_STATE_KEY = "start_checklist"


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
    """Count failed and undelivered documents in one query, matching apply_status_filter.

    ``failed_new`` are the failed documents that arrived lately.
    """
    from app.utils.question_levels import FRESH_DAYS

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
            func.max(FileRecord.created_at).label("arrived"),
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
    fresh = files.c.arrived >= datetime.now(timezone.utc) - timedelta(days=FRESH_DAYS)
    failed, failed_new, incomplete = db.query(
        func.sum(files.c.has_processing_failure),
        func.count(case(((files.c.has_processing_failure == 1) & fresh, 1))),
        func.count(case((undelivered, 1))),
    ).one()
    counts = {"failed": int(failed or 0), "failed_new": int(failed_new), STATUS_DELIVERY_INCOMPLETE: int(incomplete)}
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
    """Count what waits for the user: failures, reviews, paused destinations and questions of assistants."""
    from app.models import EmergencyContact, InboundAddress
    from app.services.emergency_folder import WAITING_STATES
    from app.services.mail_copies import paused_query
    from app.utils.agent_questions import open_questions_query
    from app.utils.attention_items import waiting_mails_query

    counts = attention_counts(db, request, owner_id)
    # Both numbers in one statement: the start page has a budget of SQL statements.
    review_count, questions, mails, emergency, copies_paused = db.query(
        _pending_review_query(db, request, owner_id).with_entities(func.count(DocumentReviewItem.id)).scalar_subquery(),
        open_questions_query(db, owner_id).with_entities(func.count(AttentionItem.id)).scalar_subquery(),
        waiting_mails_query(db, owner_id).with_entities(func.count(AttentionItem.id)).scalar_subquery(),
        db.query(func.count(EmergencyContact.id))
        .filter(EmergencyContact.owner_id == (owner_id or "default"), EmergencyContact.status.in_(WAITING_STATES))
        .scalar_subquery(),
        paused_query(db, owner_id).with_entities(func.count(InboundAddress.id)).scalar_subquery(),
    ).one()
    paused = sum(
        1 for row in integrations if row.direction == IntegrationDirection.DESTINATION and row.paused_at is not None
    )
    return {
        **counts,
        "review_count": review_count,
        "paused_count": paused,
        "questions": questions,
        "mails": mails,
        "emergency": emergency,
        "copies_paused": copies_paused,
        "total": counts["failed"] + counts[STATUS_DELIVERY_INCOMPLETE] + review_count + paused,
    }


def _newest_document_id(db: Session, request: Request, owner_id: str | None) -> int | None:
    """Return the id of the user's newest document (the checklist's "look at the result")."""
    row = (
        own_files(db.query(FileRecord.id), request, owner_id)
        .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
        .first()
    )
    return int(row.id) if row else None


def _checklist(
    db: Session,
    owner_id: str | None,
    integrations: list[Any],
    state: dict[str, bool],
    has_documents: bool,
    newest_document_id: int | None,
    system_destinations: int,
    profile: UserProfile | None = None,
) -> dict[str, Any]:
    """Build the setup checklist for a new account.

    Someone who answered the guided setup (#1607) sees the steps from their answers instead of "connect a source".
    """
    from app.services.setup_interview import GUIDED_SETUP_PATH, filing_confirmed, load_answers, next_steps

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
    answers = load_answers(profile)
    if answers is not None and owner_id and not state["dismissed"]:
        guided = next_steps(db, owner_id, answers, integrations, has_documents)
        filing = {"key": "filing", "done": filing_confirmed(profile, answers), "href": GUIDED_SETUP_PATH}
        steps = [*guided, steps[1], filing, *steps[2:]]
    done_count = sum(1 for step in steps if step["done"])
    return {
        "steps": steps,
        "done_count": done_count,
        "total": len(steps),
        "show": not state["dismissed"] and done_count < len(steps),
        # Without an account (authentication switched off) the browser remembers the state.
        "server_state": bool(owner_id),
    }


def setup_checklist(db: Session, request: Request, owner_id: str) -> dict[str, Any] | None:
    """Return the setup checklist by itself, or ``None`` when it was hidden or everything is done."""
    profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
    state = load_checklist_state(profile)
    if state["dismissed"]:
        return None
    newest = _newest_document_id(db, request, owner_id)
    checklist = _checklist(db, owner_id, _own_integrations(db, owner_id), state, newest is not None, newest, 0, profile)
    return checklist if checklist["show"] else None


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
        "attention": {"failed": 0, "delivery_incomplete": 0, "review_count": 0, "paused_count": 0, "total": 0},
        "upcoming": 0,
        "questions": 0,
        "mails": 0,
        "emergency": 0,
        "copies_paused": 0,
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
    """Collect the counts behind the start page's task cards and the setup checklist.

    Args:
        db: Database session.
        request: The current request (used for owner scoping).
        owner_id: The result of ``get_current_owner_id(request)``; ``None``
            when authentication is switched off.
        profile: The user's profile row, if one exists.
        document_count: Number of documents the user owns.
        system_destinations: Number of destinations configured for the whole instance.

    Returns:
        ``{"attention", "upcoming", "questions", "mails", "emergency", "copies_paused", "checklist"}``.
    """
    integrations = _own_integrations(db, owner_id)
    state = load_checklist_state(profile)
    # The newest document is only needed while the checklist can still be shown.
    newest = _newest_document_id(db, request, owner_id) if document_count and not state["dismissed"] else None
    attention = _attention(db, request, owner_id, integrations)
    return {
        "attention": attention,
        "upcoming": _upcoming(db, request, owner_id),
        "questions": attention.pop("questions"),
        "mails": attention.pop("mails"),
        "emergency": attention.pop("emergency"),
        "copies_paused": attention.pop("copies_paused"),
        "checklist": _checklist(
            db,
            owner_id,
            integrations,
            state,
            document_count > 0,
            newest,
            system_destinations,
            profile,
        ),
    }
