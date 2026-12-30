"""Change a stored split proposal by hand (#1355).

A person cuts a scan into parts or joins parts again on ``/files/splits``. This module checks such a
division and writes it into the JSON of ``document_split_proposals.parts``. It never touches a file.

No page may get lost: a page can only be left out of every part when the check itself left it out before
(a blank page or a separator sheet), or when the person throws it away. The first are remembered in ``droppable``, the
second in ``dropped``; a page in ``dropped`` may also lie inside a part. The scan itself keeps every page.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import ColumnElement, or_
from sqlalchemy.orm import Session

from app.models import DocumentSplitProposal

#: ``decided_by`` of a division that a person made.
DECIDED_BY_PERSON = "person"
#: States in which the split runs or is done; the proposal must not change any more.
LOCKED_STATUSES = ("checking", "applying", "applied")
#: States of a scan whose parts are documents of their own, or are becoming that.
SPLIT_STATUSES = ("applying", "applied")
#: A recalculation that has not answered after this time is considered lost and may be asked for again.
RECALC_STALE_AFTER = timedelta(minutes=15)

Ranges = list[tuple[int, int]]


class InvalidParts(ValueError):
    """The division does not fit the scan."""


def load_data(row: DocumentSplitProposal | SimpleNamespace) -> dict[str, Any]:
    """Return the proposal JSON of *row*, or an empty dict when there is none or it is broken."""
    try:
        data = json.loads(row.parts) if row.parts else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def ranges_of(data: dict[str, Any]) -> Ranges:
    """Return the parts in *data* as 0-based inclusive page ranges."""
    ranges: Ranges = []
    for part in data.get("parts") or []:
        try:
            ranges.append((int(part["start_page"]), int(part["end_page"])))
        except (KeyError, TypeError, ValueError):
            continue
    return ranges


def _uncovered(ranges: Ranges, page_count: int) -> set[int]:
    covered = {page for first, last in ranges for page in range(first, last + 1)}
    return set(range(page_count)) - covered


def droppable_pages(data: dict[str, Any], page_count: int) -> set[int]:
    """Return the 0-based pages that a division may leave out."""
    known = {int(page) for page in data.get("droppable") or []}
    ranges = ranges_of(data)
    return known | (_uncovered(ranges, page_count) if ranges else set())


def dropped_pages(data: dict[str, Any]) -> set[int]:
    """Return the 0-based pages a person threw away. They do not go into any letter."""
    return {int(page) for page in data.get("dropped") or []}


def check_ranges(ranges: Ranges, page_count: int, droppable: set[int], dropped: set[int] | None = None) -> None:
    """Raise :class:`InvalidParts` unless *ranges* are in order, inside the scan and lose no page.

    *dropped* are the pages the person throws away. Every part must keep at least one page.
    """
    dropped = dropped or set()
    if not ranges:
        raise InvalidParts("no_parts")
    previous = -1
    for first, last in ranges:
        if first <= previous or last < first or last >= page_count:
            raise InvalidParts("bad_range")
        previous = last
        if dropped.issuperset(range(first, last + 1)):
            raise InvalidParts("empty_part")
    if not dropped.issubset(range(page_count)):
        raise InvalidParts("bad_page")
    if _uncovered(ranges, page_count) - droppable - dropped:
        raise InvalidParts("page_missing")


def start_by_hand(row: DocumentSplitProposal, page_count: int) -> None:
    """Prepare *row* so that a person can cut a document the check saw as one piece, or could not check.

    A real proposal stays as it is. Otherwise the document starts as one part with every page: a page the check took
    for blank must not be left out without the person noticing. The caller commits.
    """
    data = load_data(row)
    if row.status in ("proposed", "needs_review") or row.status in LOCKED_STATUSES:
        return
    known = int(row.page_count or 0) == page_count
    droppable = sorted(droppable_pages(data, page_count)) if known else []
    if not (known and ranges_of(data) and str(row.detail or "").startswith("separator_")):
        data["parts"] = [{"start_page": 0, "end_page": page_count - 1, "pages": list(range(page_count))}]
        data["part_count"] = row.part_count = 1
    data["droppable"] = droppable
    data["by_hand"] = True
    data.pop("dropped", None)
    data.pop("recalc", None)
    row.parts = json.dumps(data)
    row.page_count = page_count
    row.status = "single"


def set_person_parts(
    row: DocumentSplitProposal | SimpleNamespace, ranges: Ranges, dropped: set[int] | None = None
) -> None:
    """Store *ranges* as the division a person chose, without the *dropped* pages. The caller commits.

    A caller that knows nothing about dropped pages names none, and then every page stays.
    """
    dropped = dropped or set()
    data = load_data(row)
    page_count = int(row.page_count or 0)
    droppable = droppable_pages(data, page_count)
    check_ranges(ranges, page_count, droppable, dropped)
    if ranges == ranges_of(data) and dropped == dropped_pages(data):
        return
    data["parts"] = [
        {"start_page": a, "end_page": b, "pages": [page for page in range(a, b + 1) if page not in dropped]}
        for a, b in ranges
    ]
    data["part_count"] = len(ranges)
    data["decided_by"] = DECIDED_BY_PERSON
    data["droppable"] = sorted(droppable)
    data["dropped"] = sorted(dropped)
    data.pop("recalc", None)
    row.parts = json.dumps(data)
    row.part_count = len(ranges)
    # A person looked at it, so it is no longer unsure. "single" becomes a proposal again when it is cut.
    # A document nobody took for a stack is no open question again once its cuts are taken back.
    row.status = "single" if data.get("by_hand") and len(ranges) == 1 else "proposed"


# ── Another division of a scan that is split already (#2086) ─────────────────
#
# ``again`` holds the new division while a person works on it; until they confirm it, the scan stays split as it is.
# ``earlier`` holds every division before the present one, with the names of its letters, which all stay.

_DIVISION = ("parts", "part_count", "dropped", "droppable", "decided_by")


def _part_of(data: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {name: data[name] for name in names if name in data}


def start_again(row: DocumentSplitProposal) -> None:
    """Begin a new division of a split scan with the present one. The caller holds the row and commits."""
    data = load_data(row)
    data["again"] = _part_of(data, _DIVISION)
    data["again"]["droppable"] = sorted(droppable_pages(data, int(row.page_count or 0)))
    row.parts = json.dumps(data)


def new_division(row: DocumentSplitProposal) -> SimpleNamespace | None:
    """The new division of a split scan, in the shape of an open proposal, or None when nobody works on one."""
    again = load_data(row).get("again") if row.status == "applied" else None
    if not isinstance(again, dict):
        return None
    return SimpleNamespace(
        file_id=row.file_id,
        status="proposed",
        page_count=row.page_count,
        part_count=again.get("part_count"),
        confidence=row.confidence,
        parts=json.dumps(again),
        review=None,
        reviewed_at=None,
        keep_whole=row.keep_whole,
    )


def store_new_division(row: DocumentSplitProposal, division: SimpleNamespace) -> None:
    """Write a changed *division* back. The caller holds the row and commits."""
    data = load_data(row)
    data["again"] = load_data(division)
    row.parts = json.dumps(data)


def take_new_division(row: DocumentSplitProposal) -> None:
    """Make the new division the present one, ready to be split. The caller holds the row and commits."""
    data = load_data(row)
    again = data.pop("again")
    again.pop("apply_failed", None)
    before = {name: data.pop(name) for name in (*_DIVISION, "ingest") if name in data}
    data["earlier"] = [*(data.get("earlier") or []), before]
    data |= again
    row.parts = json.dumps(data)
    row.part_count = len(ranges_of(data))
    row.status = "proposed"


def back_to_earlier(row: DocumentSplitProposal) -> bool:
    """After a new division could not be written: the scan is split as before. False when it never was."""
    data = load_data(row)
    if not data.get("earlier"):
        return False
    failed = {name: data.pop(name) for name in (*_DIVISION, "ingest") if name in data}
    failed.pop("ingest", None)
    data |= data["earlier"].pop()
    data["again"] = failed | {"apply_failed": True}
    row.parts = json.dumps(data)
    row.part_count = len(ranges_of(data))
    row.status = "applied"
    return True


def written_letters(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries of all letters ever cut from a scan, those of the present division first."""
    found = {}
    for division in (data, *reversed(data.get("earlier") or [])):
        for part in (division.get("ingest") or {}).get("parts") or []:
            found.setdefault(part.get("name"), part)
    return list(found.values())


def is_split(db: Session, file_id: int) -> bool:
    """Whether the scan was split, so that its letters stand for what is in it."""
    query = db.query(DocumentSplitProposal.id).filter(
        DocumentSplitProposal.file_id == file_id, DocumentSplitProposal.status.in_(SPLIT_STATUSES)
    )
    return query.first() is not None


def recalc_pending(data: dict[str, Any], now: datetime | None = None) -> bool:
    """True while a requested recalculation is still expected to answer."""
    recalc = data.get("recalc") or {}
    if recalc.get("outcome") or not recalc.get("requested_at"):
        return False
    try:
        requested_at = datetime.fromisoformat(recalc["requested_at"])
    except (TypeError, ValueError):
        return False
    return (now or datetime.now(timezone.utc)) - requested_at < RECALC_STALE_AFTER


def is_protected(row: DocumentSplitProposal) -> bool:
    """True when an automatic check must not replace *row*: it is running, done, judged or edited."""
    return (
        row.status in LOCKED_STATUSES or row.review is not None or load_data(row).get("decided_by") == DECIDED_BY_PERSON
    )


def protected_filter() -> ColumnElement[bool]:
    """SQL counterpart of :func:`is_protected`."""
    return or_(
        DocumentSplitProposal.status.in_(LOCKED_STATUSES),
        DocumentSplitProposal.review.isnot(None),
        DocumentSplitProposal.parts.like(f'%"decided_by": "{DECIDED_BY_PERSON}"%'),
    )
