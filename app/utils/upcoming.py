"""The "what is coming up" list (#1524): open document facts of the signed-in user, soonest first."""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Query, Session, defer

from app.config import settings
from app.models import DocumentFact, FileRecord
from app.services.same_tasks import Task, correspondent_of, group, load
from app.utils.cache import cache_delete, cache_get, cache_set
from app.utils.document_facts import STATUSES, fact_to_dict
from app.utils.start_page import own_files

#: "Due now" is everything overdue and what is due within this many days: the first two groups of the page, the card
#: on the start page and the questions in the app all count the same.
DUE_SOON_DAYS = 7
GROUP_ORDER = ("overdue", "this_week", "this_month", "later", "undated", "info")
DUE_NOW = GROUP_ORDER[:2]
#: Good to know, but nothing to do: a contract that ends by itself is never overdue.
INFO_KINDS = frozenset({"contract_end", "price_change"})
MAX_PAGE_SIZE = 200


def _key(owner_id: str | None) -> str:
    scope = (settings.multi_user_enabled, owner_id)
    return f"start:upcoming:{json.dumps(scope)}"


def invalidate_upcoming_counts(owner_id: str | None) -> None:
    """Forget the cached tile count after any fact changed."""
    cache_delete(_key(owner_id))


def _own_facts(db: Session, request: Request, owner_id: str | None, status: str) -> Query:
    query = db.query(DocumentFact, FileRecord).join(FileRecord, DocumentFact.file_id == FileRecord.id)
    return own_files(query, request, owner_id).filter(DocumentFact.status == status)


def _replaced(db: Session, owner_id: str | None) -> set[int]:
    """Return the owner's open payments that a later reminder asks for again, so their amount appears once (#1940)."""
    from app.services.payment_reminders import replaced_payments

    return set(replaced_payments(db, owner_id=owner_id if settings.multi_user_enabled else None))


def facts_query(db: Session, request: Request, owner_id: str | None) -> Query:
    """Open facts of the owner's own documents, joined to their document, without replaced payments."""
    query, replaced = _own_facts(db, request, owner_id, "open"), _replaced(db, owner_id)
    return query.filter(DocumentFact.id.notin_(replaced)) if replaced else query


def group_for(due: dt.date | None, today: dt.date, kind: str | None = None) -> str:
    """Name the group a fact belongs to: overdue, this week, this month, later, without date or only good to know."""
    if kind in INFO_KINDS or (kind == "appointment" and due is not None and due < today):
        return "info"
    if due is None:
        return "undated"
    if due < today:
        return "overdue"
    if due <= today + dt.timedelta(days=DUE_SOON_DAYS):
        return "this_week"
    if (due.year, due.month) == (today.year, today.month):
        return "this_month"
    return "later"


def tasks_of(
    db: Session,
    request: Request,
    owner_id: str | None,
    status: str = "open",
    until: dt.date | None = None,
    today: dt.date | None = None,
) -> list[tuple[str, list[Task]]]:
    """Return every task once, as its group and the facts that name it, in the order of the page.

    Whether something is overdue or only good to know matters while it is open; the others are sorted by date alone.
    """
    today = today or dt.date.today()
    query = _own_facts(db, request, owner_id, status)
    if until is not None:
        query = query.filter(DocumentFact.due_date.isnot(None), DocumentFact.due_date <= until)
    found = load(db, query)
    if found and status == "open":  # most visits to the start page end here, with nothing due
        replaced = _replaced(db, owner_id)
        found = [one for one in found if one.id not in replaced]
    tasks = [
        (group_for(facts[0].due, today, facts[0].kind if status == "open" else None), facts) for facts in group(found)
    ]
    return sorted(tasks, key=lambda one: (GROUP_ORDER.index(one[0]), one[1][0].due or dt.date.max, one[1][0].id))


def _item(fact: DocumentFact, record: FileRecord, group_name: str, also_in: list[dict[str, Any]]) -> dict[str, Any]:
    data = fact_to_dict(fact)
    data["group"] = group_name
    data["document"] = {
        "id": record.id,
        "title": _title(record),
        "correspondent": _correspondent(record),
    }
    data["also_in"] = also_in
    return data


def _title(record: Any) -> str:
    return record.document_title or record.original_filename or f"#{record.id}"


def _correspondent(record: FileRecord) -> str | None:
    return correspondent_of(record.ai_metadata)


def _items(db: Session, tasks: list[tuple[str, list[Task]]]) -> list[dict[str, Any]]:
    """Return *tasks* the way the API and the pages show them, in the same order."""
    facts = {
        fact.id: (fact, record)
        for fact, record in db.query(DocumentFact, FileRecord)
        .join(FileRecord, DocumentFact.file_id == FileRecord.id)
        .options(defer(FileRecord.ocr_text))
        .filter(DocumentFact.id.in_([some[0].id for _, some in tasks]))
    }
    others = {one.file_id for _, some in tasks for one in some[1:]}
    letters = db.query(FileRecord.id, FileRecord.document_title, FileRecord.original_filename)
    titles = {row.id: _title(row) for row in letters.filter(FileRecord.id.in_(others))} if others else {}
    return [
        _item(*facts[some[0].id], name, [{"id": one.file_id, "title": titles[one.file_id]} for one in some[1:]])
        for name, some in tasks
    ]


def upcoming_between(
    db: Session, request: Request, owner_id: str | None, first: dt.date, last: dt.date, today: dt.date | None = None
) -> dict[str, Any]:
    """Return the open tasks from *first* to *last* by day, and what a calendar of these days does not show.

    ``overdue`` counts the overdue tasks before *first*, ``undated`` those without a date, and ``next`` is the first
    day after *last* that has a task.
    """
    tasks = tasks_of(db, request, owner_id, today=today)
    dated = [(name, some, some[0].due) for name, some in tasks if some[0].due is not None]
    shown = sorted((one for one in dated if first <= one[2] <= last), key=lambda one: one[2])
    return {
        "items": _items(db, [(name, some) for name, some, _ in shown]),
        "overdue": sum(name == "overdue" and due < first for name, _, due in dated),
        "undated": sum(some[0].due is None for _, some in tasks),
        "next": min((due for _, _, due in dated if due > last), default=None),
    }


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
    """Return one page of tasks, soonest first (undated and good to know last), and the groups of this page.

    A task that several letters name is one item; ``also_in`` lists the other letters. ``total`` counts all tasks, and
    the ``count`` of a group counts all of its tasks, also those on other pages.

    ``until`` keeps facts due on or before that date, and always keeps overdue ones; undated facts are kept
    only without ``until``.
    """
    today = today or dt.date.today()
    status = status if status in STATUSES else "open"
    tasks = tasks_of(db, request, owner_id, status, until, today)
    counts = Counter(name for name, _ in tasks)
    offset = max(0, offset)
    items = _items(db, tasks[offset : offset + max(1, min(limit, MAX_PAGE_SIZE))])
    groups = [
        {"key": name, "count": counts[name], "items": [item for item in items if item["group"] == name]}
        for name in GROUP_ORDER
        if any(item["group"] == name for item in items)
    ]
    return {"total": len(tasks), "items": items, "groups": groups}


def due_now(db: Session, request: Request, owner_id: str | None, today: dt.date | None = None) -> dict[str, Any]:
    """Return how many tasks are ``overdue`` and due ``this_week``, and the letter (``file_id``) of the first.

    Dates without a letter count too (#2139).
    """
    from app.services import own_dates  # its reminders count the same tasks

    today = today or dt.date.today()
    horizon = today + dt.timedelta(days=DUE_SOON_DAYS)
    tasks = [one for one in tasks_of(db, request, owner_id, until=horizon, today=today) if one[0] in DUE_NOW]
    counts = Counter(name for name, _ in tasks)
    own = own_dates.dates_of(db, own_dates.account(owner_id), until=horizon, today=today)
    counts.update(group_for(one.due_date, today) for one in own)
    return {**{name: counts[name] for name in DUE_NOW}, "file_id": tasks[0][1][0].file_id if tasks else None}


def upcoming_count(db: Session, request: Request, owner_id: str | None, today: dt.date | None = None) -> int:
    """Count the tasks that are due now: the number on the start page tile."""
    key = _key(owner_id)
    cached = cache_get(key)
    if cached is not None and today is None:
        return int(cached)
    due = due_now(db, request, owner_id, today)
    count = sum(due[name] for name in DUE_NOW)
    cache_set(key, count, ttl=30)
    return count
