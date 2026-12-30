"""Stack page of the new interface: every page of a scan lies in its letter (#1752).

It shows one stack at a time at the classic address ``/files/splits``. ``?scan=<id>`` names a stack; without it the
newest open one appears. ``&cut=1`` comes from the page of a document that a person wants to split: the page then asks
where the next letter begins, and leads back to that document instead of on to the next stack. Changes go through ``/api/document-splits``, exactly as on the classic page.
"""

from collections.abc import Iterator
from itertools import islice
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.api.document_splits import (
    OPEN_STATUSES,
    SPLIT_STATUSES,
    _admin_tribes,
    _can_apply,
    _can_review,
    _review_item,
    _reviewable,
)
from app.models import DocumentSplitProposal, FileRecord
from app.utils.question_levels import ROUND_SIZE
from app.utils.split_edit import new_division
from app.utils.stack_letters import stack_letters
from app.utils.tribe_people import tribe_people
from app.utils.user_scope import apply_owner_filter, get_current_owner_id
from app.views.base import render_next_page

BATCH = 20
SHOWN_STATUSES = (*OPEN_STATUSES, *SPLIT_STATUSES, "single")


def _open_stacks(db: Session, request: Request, user_id: str | None, older_than: int | None = None) -> Iterator[int]:
    """Yield the ids of the scans this user may decide about, newest first, without loading all of them."""
    admin_tribes = _admin_tribes(db, user_id)
    query = (
        db.query(FileRecord)
        .join(DocumentSplitProposal, FileRecord.id == DocumentSplitProposal.file_id)
        .filter(DocumentSplitProposal.status.in_(OPEN_STATUSES), DocumentSplitProposal.review.is_(None))
    )
    if older_than is not None:
        query = query.filter(FileRecord.id < older_than)
    query = apply_owner_filter(query, request).order_by(FileRecord.id.desc())
    offset = 0
    while batch := query.offset(offset).limit(BATCH).all():
        yield from (int(record.id) for record in batch if _can_review(db, record, user_id, admin_tribes))
        offset += BATCH


def _wanted_scan(request: Request) -> int | None:
    value = request.query_params.get("scan", "")
    return int(value) if value.isascii() and value.isdigit() and len(value) < 10 else None


def _context(db: Session, request: Request) -> dict[str, Any]:
    user_id = get_current_owner_id(request)
    people = tribe_people(db, user_id)
    scan = _wanted_scan(request)
    if scan is not None:
        try:
            row, _, _ = _reviewable(db, request, scan)
            scan = scan if row.status in SHOWN_STATUSES else None
        except HTTPException:  # not theirs, or gone: show the newest open stack instead, and say nothing about it
            scan = None
    cutting = scan is not None and request.query_params.get("cut") == "1"
    if scan is None:
        scan = next(_open_stacks(db, request, user_id), None)
    if scan is None:
        return {"me": people[0], "stack": None}
    # One after the other, and from the oldest back to the newest, so that a skipped stack comes round again.
    following = None if cutting else next(_open_stacks(db, request, user_id, older_than=scan), None)
    if following is None and not cutting:
        following = next((other for other in _open_stacks(db, request, user_id) if other != scan), None)

    row, record, _ = _reviewable(db, request, scan)
    division = new_division(row) if cutting and _can_apply(db, record, user_id) else None
    if row.status in SPLIT_STATUSES and division is None:
        cutting = False
    # Until the scan is split, its letters belong to the owner of the scan; the shared intake has none yet.
    owner = None if record.tribe_intake else next((p for p in people if p.user_id in (record.owner_id, None)), None)
    item = _review_item(division or row, record, True, _can_apply(db, record, user_id))
    return {
        "me": people[0],
        "stack": {
            **item,
            "person": {"name": owner.name, "color": owner.color} if owner else None,
            "nobody": bool(record.tribe_intake),
            "letters": stack_letters(db, request, row, people)
            if row.status in SPLIT_STATUSES and division is None
            else [],
            "again": division is not None,
            "next": f"/files/splits?scan={following}" if following else "/",
            "has_next": following is not None,
            # Stacks come in blocks (ui.block() in app.js), so nobody has to know how many there are beyond the next.
            "open": 0 if cutting else sum(1 for _ in islice(_open_stacks(db, request, user_id), ROUND_SIZE + 1)),
            "cutting": cutting and item["can_apply"],
            # It was filed as a whole before, so that copy still lies in the storage next to the new letters.
            "filed_whole": bool(record.processed_file_path) and item["can_apply"],
        },
    }


def next_stack_page(request: Request, db: Session) -> Response | None:
    """Return the new stack page, or ``None`` when this request gets the classic one."""
    return render_next_page(request, "stack.html", lambda: _context(db, request), db)
