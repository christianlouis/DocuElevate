"""The "what is coming up" list (#1524): open document facts of the signed-in user, soonest first."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from fastapi import Request
from sqlalchemy import func
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import DocumentFact, FileRecord
from app.utils.cache import cache_delete, cache_get, cache_set
from app.utils.document_facts import STATUSES, fact_to_dict
from app.utils.start_page import own_files

# The start page tile counts open facts due within this many days, plus everything overdue.
TILE_WINDOW_DAYS = 14
GROUP_ORDER = ("overdue", "this_week", "this_month", "later", "undated")
MAX_PAGE_SIZE = 200


def _key(owner_id: str | None) -> str:
    scope = (settings.multi_user_enabled, owner_id)
    return f"start:upcoming:{json.dumps(scope)}"


def invalidate_upcoming_counts(owner_id: str | None) -> None:
    """Forget the cached tile count after any fact changed."""
    cache_delete(_key(owner_id))


def facts_query(db: Session, request: Request, owner_id: str | None, status: str = "open") -> Query:
    """Facts of the owner's own documents with the given status, joined to their document.

    A payment that a later reminder asks for again is left out of the open ones, so its amount appears once (#1940).
    """
    query = own_files(
        db.query(DocumentFact, FileRecord).join(FileRecord, DocumentFact.file_id == FileRecord.id), request, owner_id
    )
    query = query.filter(DocumentFact.status == status)
    return without_replaced(db, query, owner_id) if status == "open" else query


def without_replaced(db: Session, query: Query, owner_id: str | None) -> Query:
    """Leave out the owner's open payments that another entry stands for."""
    from app.services.payment_reminders import replaced_payments

    replaced = replaced_payments(db, owner_id=owner_id if settings.multi_user_enabled else None)
    return query.filter(DocumentFact.id.notin_(replaced)) if replaced else query


def group_for(due: dt.date | None, today: dt.date) -> str:
    """Name the group a fact belongs to: overdue, this week, this month, later or without date."""
    if due is None:
        return "undated"
    if due < today:
        return "overdue"
    if due <= today + dt.timedelta(days=7):
        return "this_week"
    if (due.year, due.month) == (today.year, today.month):
        return "this_month"
    return "later"


def _item(fact: DocumentFact, record: FileRecord, today: dt.date) -> dict[str, Any]:
    data = fact_to_dict(fact)
    data["group"] = group_for(fact.due_date, today)
    data["document"] = {
        "id": record.id,
        "title": record.document_title or record.original_filename or f"#{record.id}",
        "correspondent": _correspondent(record),
    }
    return data


def _correspondent(record: FileRecord) -> str | None:
    try:
        meta = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return None
    value = meta.get("correspondent") if isinstance(meta, dict) else None
    return value if isinstance(value, str) and value.strip().lower() != "unknown" else None


def upcoming_list(
    db: Session,
    request: Request,
    owner_id: str | None,
    status: str = "open",
    until: dt.date | None = None,
    limit: int = 50,
    offset: int = 0,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Return one page of facts, soonest first (undated last), with the total and the groups of this page.

    ``until`` keeps facts due on or before that date, and always keeps overdue ones; undated facts are kept
    only without ``until``.
    """
    today = today or dt.date.today()
    status = status if status in STATUSES else "open"
    query = facts_query(db, request, owner_id, status)
    if until is not None:
        query = query.filter(DocumentFact.due_date.isnot(None), DocumentFact.due_date <= until)
    total = query.with_entities(func.count(DocumentFact.id)).scalar() or 0
    limit = max(1, min(limit, MAX_PAGE_SIZE))
    rows = (
        query.order_by(DocumentFact.due_date.is_(None), DocumentFact.due_date, DocumentFact.id)
        .offset(max(0, offset))
        .limit(limit)
        .all()
    )
    items = [_item(fact, record, today) for fact, record in rows]
    groups = [
        {"key": name, "items": [item for item in items if item["group"] == name]}
        for name in GROUP_ORDER
        if any(item["group"] == name for item in items)
    ]
    return {"total": int(total), "items": items, "groups": groups}


def upcoming_count(db: Session, request: Request, owner_id: str | None, today: dt.date | None = None) -> int:
    """Count open facts that are overdue or due within ``TILE_WINDOW_DAYS``: the number on the start page tile."""
    key = _key(owner_id)
    cached = cache_get(key)
    if cached is not None and today is None:
        return int(cached)
    today = today or dt.date.today()
    horizon = today + dt.timedelta(days=TILE_WINDOW_DAYS)
    files = own_files(db.query(DocumentFact).join(FileRecord, DocumentFact.file_id == FileRecord.id), request, owner_id)
    query = files.filter(
        DocumentFact.status == "open", DocumentFact.due_date.isnot(None), DocumentFact.due_date <= horizon
    ).with_entities(func.count(DocumentFact.id))
    count = int(query.scalar() or 0)
    if count:  # most visits to the start page need no second look
        count = int(without_replaced(db, query, owner_id).scalar() or 0)
    cache_set(key, count, ttl=30)
    return count
