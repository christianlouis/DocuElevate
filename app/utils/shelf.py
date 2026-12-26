"""The newest letters of every person, for the compartments of the new interface (#1751)."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Request
from sqlalchemy import ColumnElement, and_, case, exists, func, literal
from sqlalchemy.orm import Query, Session

from app.models import DocumentRecipient, DocumentSplitProposal, FileRecord, FileShare, TribeMembership
from app.utils.active_tribe import apply_tribe_view
from app.utils.file_queries import metadata_text
from app.utils.pass_on import REASON_ADDRESSEE
from app.utils.split_edit import SPLIT_STATUSES
from app.utils.tribe_people import Person
from app.utils.user_scope import apply_owner_filter

NEW_DAYS = 7
"""A letter counts as new for this many days."""

OLD_LETTER_DAYS = 90
"""A letter whose own date is longer ago than this comes from an archive. It is filed, but it is not new post."""


@dataclass
class Letter:
    """One letter as a compartment shows it."""

    file_id: int
    title: str
    is_new: bool


@dataclass
class Compartment:
    """One person with their newest letters, oldest first so that the newest lies on top."""

    person: Person
    new: int = 0
    total: int = 0
    letters: list[Letter] = field(default_factory=list)


def was_split() -> ColumnElement[bool]:
    """Match scans that were split into letters, whether or not the whole scan is kept as well."""
    return exists().where(
        DocumentSplitProposal.file_id == FileRecord.id, DocumentSplitProposal.status.in_(SPLIT_STATUSES)
    )


def is_new(db: Session, now: datetime | None = None) -> ColumnElement[bool]:
    """Match letters that arrived in the last days, without old papers that were only scanned or imported now.

    A letter without a date of its own counts by its arrival. So does every letter before PostgreSQL 16, where the
    stored metadata cannot be searched.
    """
    now = now or datetime.now(timezone.utc)
    arrived = FileRecord.created_at >= now - timedelta(days=NEW_DAYS)
    dated, filename = metadata_text(db, "date"), metadata_text(db, "filename")
    if dated is None or filename is None:
        return arrived
    # The date of a letter, as app.utils.paperless_fields.document_date() reads it. ISO dates sort like text.
    day, limit = "____-__-__%", (now - timedelta(days=OLD_LETTER_DAYS)).date().isoformat()
    own_date = case((dated.like(day), dated), (filename.like(day), filename), else_=limit)
    # The metadata is only read for letters that arrived in these days.
    return case((arrived, func.substr(own_date, 1, 10) >= limit), else_=False)


def letters(query: Query, request: Request) -> Query:
    """Limit a ``FileRecord`` query to letters the user may see, in the Tribe they chose to work in.

    Left out: duplicates, replaced versions and scans that were split into letters, unless the person keeps the whole
    scan as well.
    """
    only_its_letters = exists().where(
        DocumentSplitProposal.file_id == FileRecord.id,
        DocumentSplitProposal.status.in_(SPLIT_STATUSES),
        DocumentSplitProposal.keep_whole.is_(False),
    )
    return apply_tribe_view(apply_owner_filter(query, request), request).filter(
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_by_id.is_(None),
        ~only_its_letters,
    )


def filed_letters(query: Query, request: Request) -> Query:
    """Like :func:`letters`, without post that still waits for a person in the Tribe inbox."""
    return letters(query, request).filter(FileRecord.assignment_pending.is_(False))


def lies_elsewhere() -> ColumnElement[bool]:
    """Match letters that lie with the person they are addressed to and not with their owner (#1142).

    Somebody who has left the Tribe does not count, so the letter is back with its owner then.
    """
    to_somebody = exists().where(
        DocumentRecipient.file_id == FileRecord.id,
        DocumentRecipient.reason == REASON_ADDRESSEE,
        DocumentRecipient.user_id != FileRecord.owner_id,
        TribeMembership.tribe_id == DocumentRecipient.tribe_id,
        TribeMembership.user_id == DocumentRecipient.user_id,
    )
    to_owner = exists().where(
        DocumentRecipient.file_id == FileRecord.id,
        DocumentRecipient.reason == REASON_ADDRESSEE,
        DocumentRecipient.user_id == FileRecord.owner_id,
    )
    return and_(to_somebody, ~to_owner)


def build_shelf(
    db: Session, request: Request, people: list[Person], per_person: int = 3, now: datetime | None = None
) -> list[Compartment]:
    """Return one compartment per person, in the order of *people*. One query.

    A letter lies with its owner, with everyone it was passed on to and with everyone it was also delivered to. One
    that is addressed to somebody else lies with them only. The compartments only ever hold letters the signed-in user
    may see, so somebody's private letters are neither shown nor counted.
    """
    shelf = {person.user_id: Compartment(person) for person in people}
    columns: tuple[Any, ...] = (
        FileRecord.id.label("file_id"),
        FileRecord.created_at.label("created_at"),
        case((is_new(db, now), 1), else_=0).label("fresh"),
    )
    if None in shelf:
        # An installation without accounts has one person, and everything is theirs.
        pairs = filed_letters(db.query(*columns, literal("").label("person")), request).subquery()
    else:
        ids = [person.user_id for person in people]
        tribes = {tribe for person in people for tribe in person.tribe_ids}
        owned = filed_letters(db.query(*columns, FileRecord.owner_id.label("person")), request).filter(
            FileRecord.owner_id.in_(ids), ~lies_elsewhere()
        )
        received = (
            filed_letters(db.query(*columns, DocumentRecipient.user_id.label("person")), request)
            .join(DocumentRecipient, DocumentRecipient.file_id == FileRecord.id)
            .filter(DocumentRecipient.user_id.in_(ids), DocumentRecipient.tribe_id.in_(tribes))
        )
        passed_on = (
            filed_letters(db.query(*columns, FileShare.shared_with_user_id.label("person")), request)
            .join(FileShare, FileShare.file_id == FileRecord.id)
            .filter(FileShare.shared_with_user_id.in_(ids), FileRecord.is_private.is_(False))
        )
        pairs = owned.union(received, passed_on).subquery()  # UNION drops further entries of the same person
        # ``Query.union`` renames the columns, so give them their names back by position.
        pairs = db.query(
            *(
                column.label(name)
                for column, name in zip(pairs.c, ("file_id", "created_at", "fresh", "person"), strict=True)
            )
        ).subquery()
    newest_first = (pairs.c.fresh.desc(), pairs.c.created_at.desc(), pairs.c.file_id.desc())
    ranked = db.query(
        pairs.c.file_id,
        pairs.c.person,
        pairs.c.fresh,
        func.row_number().over(partition_by=pairs.c.person, order_by=newest_first).label("position"),
        func.count(pairs.c.file_id).over(partition_by=pairs.c.person).label("total"),
        func.sum(pairs.c.fresh).over(partition_by=pairs.c.person).label("new"),
    ).subquery()
    rows = (
        db.query(ranked, FileRecord.document_title, FileRecord.original_filename)
        .join(FileRecord, FileRecord.id == ranked.c.file_id)
        .filter(ranked.c.position <= per_person)
        .order_by(ranked.c.position.desc())
        .all()
    )
    for row in rows:
        compartment = shelf[row.person or None]
        compartment.new, compartment.total = int(row.new or 0), int(row.total)
        compartment.letters.append(
            Letter(int(row.file_id), row.document_title or row.original_filename or "", bool(row.fresh))
        )
    return list(shelf.values())
