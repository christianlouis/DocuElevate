"""JSON work lists (failed, delivery, review counts) for the mobile app."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.utils.attention import build_delivery_list, build_failed_list
from app.utils.i18n import detect_language, translate
from app.utils.start_page import attention_counts, pending_review_count
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/attention", tags=["attention"])

DbSession = Annotated[Session, Depends(get_db)]
MAX_PAGE_SIZE = 100


def _failed_actions(group: dict[str, Any]) -> list[str]:
    """Stable action keys the client may offer for a failure group."""
    if group["cause"] == "password":
        return ["unlock"]
    return ["retry", "reprocess"] if group["can_retry"] else []


def _file_entry(doc: dict[str, Any]) -> dict[str, Any]:
    """Serialise one document row of a work list."""
    return {
        "id": doc["id"],
        "filename": doc.get("name") or doc.get("original_filename") or f"#{doc['id']}",
        "created_at": doc.get("created_at"),
    }


def _page(items: list[Any], page: int, page_size: int) -> list[Any]:
    start = (page - 1) * page_size
    return items[start : start + page_size]


@router.get("/summary")
@require_login
def attention_summary(request: Request, db: DbSession) -> dict[str, int]:
    """Counts of failed, undelivered and pending-review documents for the signed-in owner."""
    owner_id = get_current_owner_id(request)
    counts = attention_counts(db, request, owner_id)
    return {
        "failed": counts["failed"],
        "delivery": counts["delivery_incomplete"],
        "review": pending_review_count(db, request, owner_id),
    }


@router.get("/failed")
@require_login
def attention_failed(
    request: Request,
    db: DbSession,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1),
) -> dict[str, Any]:
    """Failed documents grouped by cause, one page of documents at a time."""
    page_size = min(page_size, MAX_PAGE_SIZE)
    locale = detect_language(request)
    failed = build_failed_list(db, request, get_current_owner_id(request))
    rows = [(group, doc) for group in failed["groups"] for doc in group["documents"]]
    selected: dict[str, dict[str, Any]] = {}
    for group, doc in _page(rows, page, page_size):
        cause = group["cause"]
        entry = selected.setdefault(
            cause,
            {
                "cause": cause,
                "title": translate(f"attention.cause_{cause}_title", locale),
                "hint": translate(f"attention.cause_{cause}_hint", locale),
                "actions": _failed_actions(group),
                "count": group["count"],
                "files": [],
            },
        )
        entry["files"].append(_file_entry(doc))
    return {
        "total": failed["total"],
        "page": page,
        "page_size": page_size,
        "groups": list(selected.values()),
        "allow_delete": settings.allow_file_delete,
    }


@router.get("/delivery")
@require_login
def attention_delivery(
    request: Request,
    db: DbSession,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1),
) -> dict[str, Any]:
    """Undelivered documents grouped by destination and cause, one page of documents at a time."""
    page_size = min(page_size, MAX_PAGE_SIZE)
    locale = detect_language(request)
    delivery = build_delivery_list(db, request, get_current_owner_id(request))
    rows = [
        (destination, group, doc)
        for destination in delivery["destinations"]
        for group in destination["causes"]
        for doc in group["documents"]
    ]
    selected: dict[tuple[str, str], dict[str, Any]] = {}
    for destination, group, doc in _page(rows, page, page_size):
        key = (destination["key"], group["cause"])
        entry = selected.setdefault(
            key,
            {
                "cause": group["cause"],
                "title": translate(f"delivery_list.{group['cause']}", locale),
                "hint": "",
                "actions": ["resend", "skip"],
                "count": group["count"],
                "destination": {
                    "id": destination["integration_id"],
                    "name": destination["label"],
                    "type": destination["key"].removeprefix("upload_to_"),
                },
                "files": [],
            },
        )
        entry["files"].append(_file_entry(doc))
    return {
        "total": delivery["total"],
        "page": page,
        "page_size": page_size,
        "groups": list(selected.values()),
    }
