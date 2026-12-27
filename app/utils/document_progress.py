"""Where is each document right now? Data for ``/admin/queue``.

Every query is limited to the documents of the signed-in person: being an administrator does not open other
people's documents. What runs for other accounts is only counted.
"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Request
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, IntegrationDirection, UserIntegration
from app.utils.attention import (
    CAUSE_OTHER,
    CAUSE_PASSWORD,
    CAUSE_TOO_COMPLEX,
    classify_delivery_failure,
    failure_details,
    short_delivery_error,
)
from app.utils.delivery_status import STATUS_DELIVERY_INCOMPLETE, destination_key, normalize_stage_name
from app.utils.document_summary import destination_label
from app.utils.file_queries import contains_text
from app.utils.file_status import get_files_processing_status
from app.utils.start_page import own_files

RECENT = timedelta(hours=24)
# Nothing has happened for this long: offer to start the document again. Shorter waits are normal in a full queue.
STUCK_AFTER = timedelta(hours=1)
ROWS_PER_SECTION = 25
SEARCH_LIMIT = 25
# The page refreshes itself, so one bulk import must not make it read thousands of documents each time.
CANDIDATE_LIMIT = 500

WORKING = "working"
ATTENTION = "attention"
DONE = "done"

# The five phases a person can follow, in the order a document passes them.
PHASES = ("arrived", "text", "details", "naming", "delivery")
_STAGES: tuple[tuple[str, str], ...] = (
    ("create_file_record", "arrived"),
    ("check_for_duplicates", "arrived"),
    ("split_document", "arrived"),
    ("convert_to_pdf", "arrived"),
    ("check_text", "text"),
    ("extract_text", "text"),
    ("process_with_ocr", "text"),
    ("extract_metadata_with_gpt", "details"),
    ("embed_metadata_into_pdf", "naming"),
    ("finalize_document_storage", "naming"),
    ("send_to_all_destinations", "delivery"),
)
_STAGE_ORDER = {stage: position for position, (stage, _phase) in enumerate(_STAGES)}
_STAGE_PHASE = dict(_STAGES)
# Technical steps belong to the stage a person knows.
_PART_OF = {
    "process_document": "create_file_record",
    "save_original": "create_file_record",
    "copy_file": "create_file_record",
    "route_pipeline": "create_file_record",
    "call_gotenberg": "convert_to_pdf",
    "repair_pdf": "check_text",
    "check_text_quality": "extract_text",
    "clean_scan": "process_with_ocr",
    "run_ocr_providers": "process_with_ocr",
    "embed_text_layer": "process_with_ocr",
    "compare_ocr_quality": "process_with_ocr",
    "rotate_pdf_pages": "process_with_ocr",
    "repair_text": "extract_metadata_with_gpt",
    "metadata_input_sampling": "extract_metadata_with_gpt",
    "call_ai_provider": "extract_metadata_with_gpt",
    "parse_metadata": "extract_metadata_with_gpt",
    "modify_pdf": "embed_metadata_into_pdf",
    "move_to_processed": "embed_metadata_into_pdf",
    "save_metadata_json": "embed_metadata_into_pdf",
}
_RESOLVED = ("success", "skipped", "warning")


def _stage(step_name: str) -> str | None:
    """Return the known stage a step belongs to, or ``None`` for steps that say nothing about the position."""
    name = normalize_stage_name(step_name)
    name = _PART_OF.get(name, name)
    if destination_key(name) is not None:
        return "send_to_all_destinations"
    return name if name in _STAGE_ORDER else None


def _aware(value: datetime | None) -> datetime | None:
    """SQLite returns times without a zone; they are UTC."""
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _file_query(db: Session, request: Request, owner_id: str | None) -> Query:
    return own_files(
        db.query(
            FileRecord.id,
            FileRecord.original_filename,
            FileRecord.document_title,
            FileRecord.created_at,
            FileRecord.duplicate_of_id,
        ),
        request,
        owner_id,
    )


def _candidates(db: Session, request: Request, owner_id: str | None, now: datetime) -> list[Any]:
    """Return the documents that run, wait or failed lately, and those that arrived lately.

    Above the limit the finished ones are left out first: what runs or is stuck must never be missing.
    """
    since = now - RECENT
    steps = db.query(FileProcessingStep.file_id)
    running = steps.filter(FileProcessingStep.status == "in_progress")
    failed = steps.filter(FileProcessingStep.status == "failure", FileProcessingStep.updated_at >= since)
    waiting = steps.filter(FileProcessingStep.status == "pending", FileProcessingStep.updated_at >= since)
    urgency = case((FileRecord.id.in_(running), 0), (FileRecord.id.in_(failed), 1), else_=2)
    return (
        _file_query(db, request, owner_id)
        .filter(FileRecord.superseded_by_id.is_(None))
        .filter(
            or_(
                FileRecord.id.in_(running),
                FileRecord.id.in_(failed),
                FileRecord.id.in_(waiting),
                FileRecord.created_at >= since,
            )
        )
        .order_by(urgency, FileRecord.created_at.desc(), FileRecord.id.desc())
        .limit(CANDIDATE_LIMIT)
        .all()
    )


def _search(db: Session, request: Request, owner_id: str | None, term: str) -> list[Any]:
    """Find documents by the name they arrived with or the name they have now."""
    words = [
        or_(contains_text(FileRecord.original_filename, word), contains_text(FileRecord.document_title, word))
        for word in term.split()
    ]
    return (
        _file_query(db, request, owner_id)
        .filter(and_(*words))
        .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
        .limit(SEARCH_LIMIT)
        .all()
    )


def _section(status: str) -> str:
    if status in ("failed", STATUS_DELIVERY_INCOMPLETE):
        return ATTENTION
    return WORKING if status in ("processing", "pending") else DONE


def _position(steps: list[Any]) -> tuple[str, Any | None]:
    """Return the current stage and the running step, or the next stage when nothing runs."""
    running = [step for step in steps if step.status == "in_progress" and _stage(step.step_name)]
    if running:
        step = max(running, key=lambda item: _STAGE_ORDER[_stage(item.step_name) or ""])
        return _stage(step.step_name) or "", step
    # Bookkeeping steps can stay "pending" for good, so only what comes after the last finished stage counts.
    reached = max(
        (_STAGE_ORDER[stage] for step in steps if step.status in _RESOLVED and (stage := _stage(step.step_name))),
        default=-1,
    )
    waiting = [
        _STAGE_ORDER[stage]
        for step in steps
        if step.status == "pending" and (stage := _stage(step.step_name)) and _STAGE_ORDER[stage] > reached
    ]
    position = min(waiting) if waiting else min(reached + 1, len(_STAGES) - 1)
    return _STAGES[position][0], None


def _destination_names(db: Session, owner_id: str | None) -> dict[int, str]:
    if not owner_id:
        return {}
    rows = db.query(UserIntegration.id, UserIntegration.name, UserIntegration.integration_type).filter_by(
        owner_id=owner_id, direction=IntegrationDirection.DESTINATION
    )
    return {row.id: row.name or row.integration_type for row in rows}


def _describe(
    db: Session,
    request: Request,
    owner_id: str | None,
    files: list[Any],
    statuses: dict[int, dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    """Build one row per document: its name, where it is, since when, and what can be done."""
    if not files:
        return []
    ids = [file.id for file in files]
    steps: dict[int, list[Any]] = defaultdict(list)
    for step in db.query(
        FileProcessingStep.file_id,
        FileProcessingStep.step_name,
        FileProcessingStep.status,
        FileProcessingStep.started_at,
        FileProcessingStep.updated_at,
    ).filter(FileProcessingStep.file_id.in_(ids)):
        steps[step.file_id].append(step)
    failures = failure_details(db, [i for i in ids if statuses[i]["status"] == "failed"])
    names = _destination_names(db, owner_id)
    parts = dict(
        own_files(db.query(FileRecord.split_parent_id, func.count(FileRecord.id)), request, owner_id)
        .filter(FileRecord.split_parent_id.in_(ids))
        .group_by(FileRecord.split_parent_id)
        .all()
    )
    twins = {file.duplicate_of_id for file in files if file.duplicate_of_id}
    known_twins = (
        {row.id for row in own_files(db.query(FileRecord.id), request, owner_id).filter(FileRecord.id.in_(twins))}
        if twins
        else set()
    )

    rows = []
    for file in files:
        status = statuses[file.id]
        section = _section(status["status"])
        own_steps = steps[file.id]
        original = file.original_filename or f"#{file.id}"
        row: dict[str, Any] = {
            "id": file.id,
            "name": file.document_title or original,
            "uploaded_as": original if file.document_title and file.document_title != original else None,
            "created_at": file.created_at,
            "section": section,
            "status": status["status"],
            "parts": parts.get(file.id, 0),
            "duplicate_of": file.duplicate_of_id if file.duplicate_of_id in known_twins else None,
        }
        if section == WORKING:
            stage, step = _position(own_steps)
            last = max(
                (moment for item in own_steps if (moment := _aware(item.updated_at))),
                default=_aware(file.created_at) or now,
            )
            since = (_aware(step.started_at) if step else None) or last
            row |= {
                "stage": stage,
                "phase": PHASES.index(_STAGE_PHASE[stage]) + 1,
                "running": step is not None,
                "minutes": max(0, int((now - since).total_seconds() // 60)),
                "can_restart": step is None and now - last >= STUCK_AFTER,
            }
        elif status["status"] == "failed":
            failure = failures.get(file.id, {})
            cause = failure.get("cause", CAUSE_OTHER)
            row |= {
                "cause": cause,
                "stage": _stage(failure.get("step", "")),
                "error": short_delivery_error(failure.get("error", "")) if cause == CAUSE_OTHER else "",
                "needs_password": cause == CAUSE_PASSWORD,
                "can_restart": cause in (CAUSE_OTHER, CAUSE_TOO_COMPLEX),
            }
        elif status["status"] == STATUS_DELIVERY_INCOMPLETE:
            failed = [item for item in status["destinations"] if item["status"] == "failure"]
            row["destinations"] = [
                {
                    "step": item["step_name"],
                    "label": label,
                    "cause": classify_delivery_failure(item["error"]),
                    "error": short_delivery_error(item["error"] or ""),
                }
                for item in failed
                # Without an own name the destination belongs to somebody else or is gone.
                if (label := destination_label(item["destination"], names))
            ]
        else:
            row["places"] = sorted(
                label
                for item in status["destinations"]
                if item["status"] == "success" and (label := destination_label(item["destination"], names))
            )
        rows.append(row)
    return rows


def _running_for_others(db: Session, request: Request, owner_id: str | None) -> int:
    """Count the documents of other accounts that are running, without reading anything about them."""
    if not settings.multi_user_enabled:
        return 0
    running = db.query(FileProcessingStep.file_id).filter(FileProcessingStep.status == "in_progress").distinct()
    total = db.query(func.count(FileRecord.id)).filter(FileRecord.id.in_(running)).scalar() or 0
    own = (
        own_files(db.query(func.count(FileRecord.id)), request, owner_id).filter(FileRecord.id.in_(running)).scalar()
        or 0
    )
    return max(0, total - own)


def build_progress(
    db: Session, request: Request, owner_id: str | None, search: str | None = None, now: datetime | None = None
) -> dict[str, Any]:
    """Return the person's documents grouped by what happens to them now.

    With ``search`` the result is one flat list ``found`` over the whole archive, whatever state a document is in.
    Otherwise ``sections`` holds ``attention``, ``working`` and ``done`` of the last 24 hours, each with its rows
    and its total (a lower bound when ``at_least`` is set), and ``others`` counts running documents of other accounts.
    """
    now = now or datetime.now(timezone.utc)
    term = (search or "").strip()
    if term:
        files = _search(db, request, owner_id, term)
        statuses = get_files_processing_status(db, [file.id for file in files])
        return {"search": term, "found": _describe(db, request, owner_id, files, statuses, now)}

    files = _candidates(db, request, owner_id, now)
    statuses = get_files_processing_status(db, [file.id for file in files])
    grouped: dict[str, list[Any]] = {ATTENTION: [], WORKING: [], DONE: []}
    for file in files:
        section = _section(statuses[file.id]["status"])
        created = _aware(file.created_at)
        # An old document is only here because one of its steps moved; it did not just arrive.
        if section == DONE and (created is None or created < now - RECENT):
            continue
        grouped[section].append(file)
    for group in grouped.values():
        group.sort(key=lambda file: (_aware(file.created_at) or now, file.id), reverse=True)
    capped = len(files) == CANDIDATE_LIMIT
    shown = [file for group in grouped.values() for file in group[:ROWS_PER_SECTION]]
    rows = {row["id"]: row for row in _describe(db, request, owner_id, shown, statuses, now)}
    return {
        "search": "",
        "sections": [
            {
                "key": key,
                "total": len(group),
                "at_least": capped and key != ATTENTION,
                "rows": [rows[file.id] for file in group[:ROWS_PER_SECTION]],
            }
            for key, group in grouped.items()
        ],
        "others": _running_for_others(db, request, owner_id),
    }
