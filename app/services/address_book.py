"""The address book of a person (#2063): filled from the own letters by fixed rules, corrected by hand, used while typing.

There is one address per other side. The newest letter wins, and what a person wrote or used is never overwritten.
Only the owner of a document gets its sender's address, and documents of protection level E are not read. No AI.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any

from sqlalchemy import case, or_
from sqlalchemy.orm import Session

from app.models import FileRecord, LetterAddress
from app.services import matters
from app.services.letter_pdf import Address
from app.utils.contracts import provider_key
from app.utils.letter_reading import find_address
from app.utils.protection import LEVEL_E, effective_level, metadata_of

logger = logging.getLogger(__name__)

#: Where an entry comes from.
PERSON, LETTER = "person", "letter"
MAX_WORDS = 6
_FIELDS = ("name", "extra", "street", "zip", "city", "country")


def account_key(record: FileRecord) -> str:
    """Return the owner under which the addresses of a document are kept."""
    return str(record.owner_id or "default")


def _entry(db: Session, owner_id: str, party_key: str) -> LetterAddress | None:
    return db.query(LetterAddress).filter_by(owner_id=owner_id, party_key=party_key[:200]).one_or_none()


def _own(db: Session, owner_id: str) -> list[Address]:
    row = _entry(db, owner_id, "")
    return [Address(**{key: str(getattr(row, key) or "") for key in _FIELDS})] if row is not None else []


def read_letter(
    db: Session, record: FileRecord, metadata: dict[str, Any] | None = None, content: str | None = None
) -> bool:
    """Take the sender's address from a letter into the address book. Safe to repeat; the caller commits.

    Args:
        db: Database session.
        record: The letter.
        metadata: Its details when they are not stored with it yet.
        content: Its text when it is not stored with it yet.

    Returns:
        Whether the address book changed.
    """
    if effective_level(record) == LEVEL_E or not matters.takes_part(db, record):
        return False
    if matters.direction_of(db, int(record.id)) == "out":
        return False
    metadata = metadata_of(record) if metadata is None else metadata
    name = matters.counterparty_of(metadata)
    key, owner_id = provider_key(name)[:200], account_key(record)
    if len(key) < 3:
        return False
    day = matters.letter_day(record, metadata)
    known = _entry(db, owner_id, key)
    if known is not None and (known.source == PERSON or known.hidden or _newer(known.letter_day, day)):
        return False
    found = find_address(content if content is not None else str(record.ocr_text or ""), name, _own(db, owner_id))
    if found is None:
        return False
    values = {"name": found.name, "street": found.street, "zip": found.zip, "city": found.city}
    if known is None:
        known = LetterAddress(owner_id=owner_id, party_key=key, source=LETTER)
        db.add(known)
    elif known.letter_day == day and all(getattr(known, field) == value for field, value in values.items()):
        return False
    for field, value in values.items():
        setattr(known, field, value)
    known.file_id, known.letter_day = record.id, day
    db.flush()
    return True


def _newer(known: dt.date | None, day: dt.date | None) -> bool:
    return known is not None and (day is None or known > day)


def read_letter_safely(db: Session, record: FileRecord, metadata: dict[str, Any], content: str) -> None:
    """Run :func:`read_letter` inside the caller's work and never let it stop that work."""
    try:
        with db.begin_nested():
            read_letter(db, record, metadata, content)
    except Exception as exc:  # noqa: BLE001 - the address book is optional
        logger.warning("Could not read the address of file %s (%s)", record.id, type(exc).__name__)


def read_older(db: Session, owner_id: str | None, *, since: dt.date, apply: bool) -> dict[str, int]:
    """Read the letters that came in since *since*, newest first. Without *apply* nothing is stored."""
    owned = FileRecord.owner_id.is_(None) if owner_id is None else FileRecord.owner_id == owner_id
    ids = [
        int(row.id)
        for row in db.query(FileRecord.id)
        .filter(owned, FileRecord.deleted_at.is_(None), FileRecord.is_duplicate.is_(False))
        .filter(FileRecord.ai_metadata.isnot(None), FileRecord.created_at >= dt.datetime.combine(since, dt.time()))
        .order_by(FileRecord.id.desc())
    ]
    account = owner_id or "default"
    before = {str(row.party_key) for row in db.query(LetterAddress.party_key).filter_by(owner_id=account)}
    changed = 0
    for start in range(0, len(ids), 200):
        for record in db.query(FileRecord).filter(FileRecord.id.in_(ids[start : start + 200])):
            changed += read_letter(db, record)
        if apply:
            db.commit()
        db.expunge_all()
    after = {str(row.party_key) for row in db.query(LetterAddress.party_key).filter_by(owner_id=account)}
    if not apply:
        db.rollback()
    return {"letters": len(ids), "read": changed, "new_addresses": len(after - before)}


def _matching(db: Session, owner_id: str, text: str) -> Any:
    query = db.query(LetterAddress).filter(
        LetterAddress.owner_id == owner_id, LetterAddress.party_key != "", LetterAddress.hidden.is_(False)
    )
    for word in re.split(r"[\s,]+", text.strip())[:MAX_WORDS]:
        if word:
            fields = (
                LetterAddress.name,
                LetterAddress.extra,
                LetterAddress.street,
                LetterAddress.zip,
                LetterAddress.city,
            )
            query = query.filter(or_(*(field.icontains(word, autoescape=True) for field in fields)))
    return query


def suggest(db: Session, owner_id: str, text: str, limit: int = 6) -> list[LetterAddress]:
    """Return the entries that fit what was typed: the person's own first, then names that begin like it."""
    if len(text.strip()) < 2:
        return []
    begins = LetterAddress.name.istartswith(text.strip(), autoescape=True)
    return (
        _matching(db, owner_id, text)
        .order_by(
            case((LetterAddress.source == PERSON, 0), else_=1),
            case((begins, 0), else_=1),
            LetterAddress.letter_day.desc(),
            LetterAddress.name,
        )
        .limit(limit)
        .all()
    )


def entries(
    db: Session, owner_id: str, text: str = "", offset: int = 0, limit: int = 50
) -> tuple[list[LetterAddress], int]:
    """Return one page of the address book by name, and how many entries fit."""
    query = _matching(db, owner_id, text)
    return query.order_by(LetterAddress.name, LetterAddress.id).offset(offset).limit(limit).all(), query.count()


def keep(db: Session, owner_id: str, address: dict[str, str], party_key: str | None = None) -> LetterAddress | None:
    """Keep an address the person wrote or used. An empty *party_key* is the own address. The caller commits."""
    key = (provider_key(address["name"]) if party_key is None else party_key)[:200]
    if not key and party_key is None:
        return None
    row = _entry(db, owner_id, key)
    if row is None:
        row = LetterAddress(owner_id=owner_id, party_key=key)
        db.add(row)
    for field in _FIELDS:
        setattr(row, field, address.get(field, ""))
    row.source, row.hidden, row.file_id, row.letter_day = PERSON, False, None, None
    db.flush()
    return row


def remove(db: Session, row: LetterAddress) -> None:
    """Delete the address. Its name stays as a mark, so that the next letter does not bring it back. Caller commits."""
    for field in _FIELDS:
        setattr(row, field, "")
    row.hidden, row.file_id, row.letter_day = True, None, None


def change(db: Session, row: LetterAddress, address: dict[str, str]) -> LetterAddress | None:
    """Correct an entry. Under a new name it replaces an entry that has this name already. The caller commits."""
    owner_id, old_key = str(row.owner_id), str(row.party_key)
    changed = keep(db, owner_id, address)
    if changed is not None and changed.party_key != old_key:
        remove(db, row)
    return changed


def as_dict(row: LetterAddress) -> dict[str, Any]:
    """Return one entry for the API."""
    return {
        "id": row.id,
        "address": {field: str(getattr(row, field) or "") for field in _FIELDS},
        "source": row.source,
        "file_id": row.file_id,
        "letter_day": row.letter_day,
    }
