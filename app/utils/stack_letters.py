"""The letters a split stack scan became, with the people they are for (#1752)."""

import json
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.models import DocumentRecipient, DocumentSplitProposal, FileRecord
from app.utils.pass_on import REASON_ADDRESSEE
from app.utils.split_edit import load_data
from app.utils.tribe_people import Person
from app.utils.user_scope import apply_owner_filter


def missing_pages(record: FileRecord) -> tuple[int, int | None]:
    """Return how many pages the letter lacks, and the number of the page when exactly one is known to be missing."""
    if record.page_completeness != "incomplete":
        return 0, None
    try:
        detail = json.loads(str(record.page_completeness_detail or "{}"))
        count = int(detail.get("missing_pages") or 0)
        gaps = [
            number
            for run in detail.get("runs") or []
            for number in range(1, int(run["total"]) + 1)
            if number not in run["numbers"]
        ]
    except (AttributeError, KeyError, TypeError, ValueError):
        return 1, None
    return max(count, 1), gaps[0] if count == 1 and len(gaps) == 1 else None


def stack_letters(
    db: Session, request: Request, row: DocumentSplitProposal, people: list[Person]
) -> list[dict[str, Any]]:
    """Return the letters made from one scan that the user may see, each with its place in the stack.

    ``part`` counts from 0 and matches the parts of the proposal. ``title`` is empty while the letter is still being
    read. A letter that is addressed to somebody else shows them and not the owner of the scan. Someone outside of *people* is left out, so no name of a stranger appears.
    """
    names = [str(part.get("name")) for part in (load_data(row).get("ingest") or {}).get("parts") or []]
    query = db.query(FileRecord).filter(FileRecord.split_parent_id == row.file_id)
    records = {str(record.original_filename): record for record in apply_owner_filter(query, request).all()}
    by_id = {person.user_id: person for person in people}
    recipients: dict[int, list[str]] = {}
    addressed: dict[int, list[str]] = {}
    if records:
        found = (
            db.query(DocumentRecipient.file_id, DocumentRecipient.user_id, DocumentRecipient.reason)
            .filter(DocumentRecipient.file_id.in_([record.id for record in records.values()]))
            .order_by(DocumentRecipient.id)
        )
        for file_id, user_id, reason in found:
            if reason == REASON_ADDRESSEE:
                addressed.setdefault(file_id, []).append(user_id)
            recipients.setdefault(file_id, []).append(user_id)

    letters = []
    for part, name in enumerate(names):
        record = records.get(name)
        if record is None:
            continue
        waiting = bool(record.assignment_pending)
        file_id = int(record.id)
        owners = [] if waiting else dict.fromkeys([record.owner_id, *recipients.get(file_id, [])])
        if file_id in addressed and not waiting:
            owners = dict.fromkeys(addressed[file_id])
        count, number = missing_pages(record)
        letters.append(
            {
                "part": part,
                "file_id": file_id,
                "title": record.document_title or "",
                "people": [{"name": by_id[who].name, "color": by_id[who].color} for who in owners if who in by_id],
                "waiting": waiting,
                "missing": count,
                "missing_page": number,
                "inbox": str(record.tribe_id) if waiting else "",
            }
        )
    return letters
