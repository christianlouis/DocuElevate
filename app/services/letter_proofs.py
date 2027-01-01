"""Letters that a person posted without DocuElevate: the day, the way, the number and the scanned receipt (#1945).

The person's word is all there is, so these letters count as sent and never as delivered.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord, LetterProof
from app.services import letters, matters
from app.utils.attention_items import document_name

#: An ordinary letter, registered into the letter box, registered against signature, fax, handed in.
WAYS = ("letter", "drop", "hand", "fax", "person")
#: So many notes one letter may have.
MOST = 10


class TooManyProofs(ValueError):
    """The letter has as many notes as it may have."""


def add(
    db: Session,
    owner_id: str,
    record: FileRecord,
    *,
    way: str,
    sent_on: dt.date,
    tracking_code: str = "",
    receipt: FileRecord | None = None,
) -> LetterProof:
    """Note that *record* was posted, and bring its matter up to date. The caller checked who owns both and commits.

    The same note again returns the first one.

    Raises:
        TooManyProofs: There are :data:`MOST` notes already.
    """
    code = "".join(tracking_code.split()) or None
    values = {"way": way, "sent_on": sent_on, "tracking_code": code, "proof_file_id": receipt.id if receipt else None}
    notes = db.query(LetterProof).filter_by(owner_id=owner_id, file_id=record.id)
    known = notes.filter_by(**values).first()
    if known is not None:
        return known
    if notes.count() >= MOST:
        raise TooManyProofs
    row = LetterProof(owner_id=owner_id, file_id=record.id, **values)
    db.add(row)
    matters.follow_sending(db, record)
    return row


def remove(db: Session, row: LetterProof) -> None:
    """Delete a note. The receipt stays a document. The caller commits."""
    record = db.get(FileRecord, row.file_id)
    db.delete(row)
    db.flush()
    if record is not None:
        matters.follow_sending(db, record)


def proofs_of(db: Session, owner_id: str, file_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    """Return the notes of *owner_id* for each document, the newest first."""
    rows = (
        db.query(LetterProof)
        .filter(LetterProof.owner_id == owner_id, LetterProof.file_id.in_(list(file_ids)))
        .order_by(LetterProof.sent_on.desc(), LetterProof.id.desc())
        .all()
    )
    receipts = {
        int(one.id): document_name(one)
        for one in db.query(FileRecord).filter(
            FileRecord.id.in_([row.proof_file_id for row in rows if row.proof_file_id]), FileRecord.deleted_at.is_(None)
        )
    }
    found: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        title = receipts.get(int(row.proof_file_id)) if row.proof_file_id else None
        found.setdefault(int(row.file_id), []).append(
            {
                "id": int(row.id),
                "file_id": int(row.file_id),
                "way": row.way,
                "sent_on": row.sent_on,
                "tracking_code": row.tracking_code,
                "tracking_url": letters.tracking_url(row) if row.way in ("drop", "hand") else None,
                "receipt": {"id": int(row.proof_file_id), "title": title} if title is not None else None,
            }
        )
    return found
