"""API endpoints for human review queue items."""

from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, field_validator
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session, defer

from app.auth import require_login
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, DocumentReviewItem, FileRecord
from app.utils.ai_quality import quality_info
from app.utils.attention_items import KIND_REVIEW, close_for_file
from app.utils.decision_cards import nothing_doubtful
from app.utils.file_metadata import MetadataPatch, apply_metadata_patch, stored_metadata
from app.utils.metadata_learning import record_corrections
from app.utils.metadata_prompt import filename_date
from app.utils.start_page import invalidate_attention_counts, own_files
from app.utils.user_scope import get_current_owner_id, has_file_role

router = APIRouter(prefix="/review-queue", tags=["review-queue"])

DbSession = Annotated[Session, Depends(get_db)]
ReviewSort = Literal["newest", "oldest", "confidence_asc", "confidence_desc"]
ReviewGroup = Literal["all", "nothing", "unsure"]


class BulkReviewResolution(BaseModel):
    """Resolve or dismiss a bounded selection of pending review items."""

    model_config = ConfigDict(extra="forbid", strict=True)
    item_ids: list[PositiveInt] = Field(min_length=1, max_length=200)
    status: Literal["resolved", "dismissed"]


class ReviewResolution(BaseModel):
    status: Literal["resolved", "dismissed"] = "resolved"
    metadata: MetadataPatch | None = None
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("metadata", mode="before")
    @classmethod
    def normalize_sender(cls, value: Any) -> Any:
        """Accept the review API's legacy sender spelling before shared validation."""
        if isinstance(value, dict) and "sender" in value and "absender" not in value:
            value = value.copy()
            value["absender"] = value.pop("sender")
        return value


def _to_review_response(
    item: DocumentReviewItem, file_record: FileRecord, has_text: bool | None = None
) -> dict[str, Any]:
    """Convert a review queue row and file record to an API response."""
    stored = stored_metadata(file_record)
    # Never include raw OCR, repair history or provider details in the list.
    metadata = {key: stored.get(key) for key in MetadataPatch.model_fields}
    metadata["absender"] = metadata["absender"] or stored.get("sender")
    metadata["empfaenger"] = metadata["empfaenger"] or stored.get("recipient")
    if not metadata["date"] and isinstance(metadata["filename"], str):
        metadata["date"] = filename_date(metadata["filename"])
    return {
        "id": item.id,
        "file_id": item.file_id,
        "status": item.status,
        "reason": item.reason,
        "confidence_score": item.confidence_score,
        "created_by": item.created_by,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "file": {
            "id": file_record.id,
            "original_filename": file_record.original_filename,
            "document_title": file_record.document_title,
            "ai_metadata": metadata,
            "has_text": has_text if has_text is not None else bool((file_record.ocr_text or "").strip()),
            "mime_type": file_record.mime_type,
            "owner_id": file_record.owner_id,
            "created_at": file_record.created_at,
        },
    }


def review_items(
    db: Session,
    request: Request,
    *,
    status: str,
    sort: ReviewSort,
    offset: int,
    limit: int,
    group: ReviewGroup | None = None,
) -> dict[str, Any]:
    """Page through the owner's queue, optionally counting and filtering the two web groups."""
    text = func.coalesce(FileRecord.ocr_text, "")
    for whitespace in ("\n", "\r", "\t", "\f"):
        text = func.replace(text, whitespace, "")
    has_text = func.length(func.trim(text)) > 0
    query = own_files(
        db.query(DocumentReviewItem, FileRecord, has_text.label("has_text")).join(
            FileRecord, DocumentReviewItem.file_id == FileRecord.id
        ),
        request,
        get_current_owner_id(request),
    )
    if status != "all":
        query = query.filter(DocumentReviewItem.status == status)
    result: dict[str, Any] = {"status": status}
    if group is None:
        total = query.with_entities(func.count(DocumentReviewItem.id)).scalar() or 0
    else:
        nothing = or_(func.coalesce(DocumentReviewItem.confidence_score, -1) == 0, ~has_text)
        count = func.count(DocumentReviewItem.id)
        all_items, unrecognised = query.with_entities(count, func.count(case((nothing, 1)))).one()
        counts = {"all": all_items, "nothing": unrecognised, "unsure": all_items - unrecognised}
        result["counts"] = counts
        total = counts[group]
        if group != "all":
            query = query.filter(nothing if group == "nothing" else ~nothing)
        # A resolution can remove the last item on the last page.
        offset = min(offset, max(total - 1, 0) // limit * limit)
        result["page"] = offset // limit + 1

    created, item_id = DocumentReviewItem.created_at, DocumentReviewItem.id
    score = DocumentReviewItem.confidence_score
    order = {
        "newest": (created.desc(), item_id.desc()),
        "oldest": (created.asc(), item_id.asc()),
        "confidence_asc": (score.is_(None), score.asc(), created.desc(), item_id.desc()),
        "confidence_desc": (score.is_(None), score.desc(), created.desc(), item_id.desc()),
    }
    rows = query.options(defer(FileRecord.ocr_text)).order_by(*order[sort]).offset(offset).limit(limit).all()
    choices = quality_info(db, (record for _, record, _ in rows))
    result["items"] = [
        {**_to_review_response(item, record, present), **choices[record.id]} for item, record, present in rows
    ]
    result["total"] = total
    return result


@router.get("/", summary="List documents queued for human review")
@require_login
def list_review_queue(
    request: Request,
    db: DbSession,
    status: str = Query(default="pending", pattern="^(pending|resolved|dismissed|all)$"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    sort: ReviewSort = "newest",
) -> dict[str, Any]:
    """Return the owner's review items and the total before pagination."""
    return review_items(db, request, status=status, sort=sort, offset=offset, limit=limit)


@router.post("/bulk-resolve", summary="Resolve or dismiss up to 200 pending review items")
@require_login
def bulk_resolve_review_items(body: BulkReviewResolution, request: Request, db: DbSession) -> dict[str, list[int]]:
    """Close only pending items owned by the caller, without disclosing other IDs."""
    owner_id = get_current_owner_id(request)
    query = own_files(
        db.query(DocumentReviewItem, FileRecord).join(FileRecord, DocumentReviewItem.file_id == FileRecord.id),
        request,
        owner_id,
    )
    rows = (
        query.filter(DocumentReviewItem.id.in_(body.item_ids), DocumentReviewItem.status == "pending")
        .options(defer(FileRecord.ocr_text), defer(FileRecord.ai_metadata))
        .order_by(DocumentReviewItem.id)
        .with_for_update()
        .all()
    )
    changed = []
    now = datetime.now(timezone.utc)
    for item, record in rows:
        if not has_file_role(record, owner_id, db, minimum_role=FILE_SHARE_ROLE_EDITOR):
            continue
        item.status = body.status
        item.resolved_at = now
        item.resolved_by = owner_id
        changed.append(item.id)
        close_for_file(db, KIND_REVIEW, int(record.id), actor=owner_id, channel="web")
    db.commit()
    if changed:
        invalidate_attention_counts(owner_id)
    return {"changed_ids": changed}


@router.post("/{item_id}/resolve", summary="Edit metadata and resolve a review item")
@require_login
def resolve_review_item(item_id: int, body: ReviewResolution, request: Request, db: DbSession) -> dict[str, Any]:
    owner_id = get_current_owner_id(request)
    row = (
        db.query(DocumentReviewItem, FileRecord)
        .join(FileRecord, DocumentReviewItem.file_id == FileRecord.id)
        .filter(DocumentReviewItem.id == item_id)
    )
    row = own_files(row, request, owner_id).with_for_update().first()
    if not row:
        raise HTTPException(status_code=404, detail="Review item not found")
    item, file_record = row
    if not has_file_role(file_record, owner_id, db, minimum_role=FILE_SHARE_ROLE_EDITOR):
        raise HTTPException(status_code=404, detail="Review item not found")
    if item.status != "pending":
        raise HTTPException(status_code=409, detail="Review item has already been resolved")
    if body.metadata is not None:
        previous = stored_metadata(file_record)
        apply_metadata_patch(file_record, body.metadata)
        changed = body.metadata.model_dump(exclude_unset=True)
        record_corrections(db, file_record, previous, changed, file_record.owner_id or owner_id)
    item.status = body.status
    item.resolved_by = owner_id
    item.resolution_note = body.note
    item.resolved_at = datetime.now(timezone.utc)
    close_for_file(db, KIND_REVIEW, int(file_record.id), actor=owner_id, channel="web")
    db.commit()
    invalidate_attention_counts(owner_id)
    db.refresh(item)
    return _to_review_response(item, file_record)


def enqueue_low_confidence_review(
    db: Session, file_record: FileRecord, metadata: dict[str, Any], threshold: int
) -> DocumentReviewItem | None:
    """Queue a document once when extraction confidence is below the threshold."""
    try:
        confidence = int(metadata.get("confidence_score"))
    except (TypeError, ValueError):
        confidence = None
    repair = metadata.get("text_repair")
    unreadable = (
        isinstance(repair, dict)
        and repair.get("ran") is True
        and repair.get("result") != "skipped"
        and (
            (confidence is not None and confidence <= 10)
            or all(str(metadata.get(key, "")).strip().lower() == "unknown" for key in ("absender", "empfaenger"))
        )
    )
    if not unreadable and (confidence is None or confidence >= threshold):
        return None
    if not unreadable and nothing_doubtful(file_record):
        return None  # the AI had a doubt it cannot name, and there is no detail a person could correct
    existing = (
        db.query(DocumentReviewItem)
        .filter(DocumentReviewItem.file_id == file_record.id, DocumentReviewItem.status == "pending")
        .first()
    )
    if existing:
        if unreadable:
            existing.reason = "text_unreadable"
            existing.confidence_score = confidence
        return existing
    item = DocumentReviewItem(
        file_id=file_record.id,
        reason="text_unreadable"
        if unreadable
        else f"Extraction confidence {confidence} is below threshold {threshold}",
        confidence_score=confidence,
        status="pending",
        created_by="system",
    )
    db.add(item)
    return item
