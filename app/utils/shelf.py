"""The newest letters of every person, for the compartments of the new interface (#1751)."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Request
from sqlalchemy import ColumnElement, and_, case, exists, func, literal
from sqlalchemy.orm import Query, Session

from app.models import DocumentRecipient, DocumentSplitProposal, FileRecord, FileShare, TribeMembership
from app.services.duplicate_check import is_held
from app.utils.active_tribe import apply_tribe_view
from app.utils.file_queries import metadata_text
from app.utils.pass_on import REASON_ADDRESSEE
from app.utils.split_edit import SPLIT_STATUSES
from app.utils.tribe_people import Person
from app.utils.user_scope import apply_owner_filter

NEW_DAYS = 7
"""This week: a letter is from it by its own date, and a document was added in it by its arrival."""

THIS_WEEK = 2
ADDED = 1
"""How new a letter is, see :func:`novelty`."""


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
    new: int = 0  # letters from this week
    added: int = 0  # what else came in this week
    total: int = 0
    letters: list[Letter] = field(default_factory=list)


def was_split() -> ColumnElement[bool]:
    """Match scans that were split into letters, whether or not the whole scan is kept as well."""
    return exists().where(
        DocumentSplitProposal.file_id == FileRecord.id, DocumentSplitProposal.status.in_(SPLIT_STATUSES)
    )


def novelty(db: Session, now: datetime | None = None) -> ColumnElement[int]:
    """Say how new a letter is: ``THIS_WEEK``, ``ADDED`` or 0.

    ``THIS_WEEK`` goes by the date in the letter. ``ADDED`` is everything else that came into DocuElevate in the last
    days: older letters, and documents without a date of their own, such as photos. Before PostgreSQL 16 the stored
    metadata cannot be searched, so nothing there is said to be from this week.
    """
    now = now or datetime.now(timezone.utc)
    arrived = FileRecord.created_at >= now - timedelta(days=NEW_DAYS)
    dated, filename = metadata_text(db, "date"), metadata_text(db, "filename")
    if dated is None or filename is None:
        return case((arrived, ADDED), else_=0)
    # The date of a letter, as app.utils.paperless_fields.document_date() reads it. ISO dates sort like text.
    day = "____-__-__%"
    own_date = func.substr(case((dated.like(day), dated), (filename.like(day), filename), else_=""), 1, 10)
    # A date further ahead than tomorrow, where it may already be, was misread or is not the date of the letter.
    first, last = ((now + timedelta(days=days)).date().isoformat() for days in (-NEW_DAYS, 1))
    # The metadata is only read for letters that arrived in these days.
    return case((arrived, case((own_date.between(first, last), THIS_WEEK), else_=ADDED)), else_=0)


def letters(query: Query, request: Request) -> Query:
    """Limit a ``FileRecord`` query to letters the user may see, in the Tribe they chose to work in.

    Left out: duplicates, replaced versions and scans that were split into letters, unless the person keeps the whole
    scan as well. So is a document that waits for an answer, because it may be a second copy.
    """
    only_its_letters = exists().where(
        DocumentSplitProposal.file_id == FileRecord.id,
        DocumentSplitProposal.status.in_(SPLIT_STATUSES),
        DocumentSplitProposal.keep_whole.is_(False),
    )
    return apply_tribe_view(apply_owner_filter(query, request), request).filter(
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_by_id.is_(None),
        ~is_held(),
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
        novelty(db, now).label("fresh"),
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
        *(
            func.sum(case((pairs.c.fresh == level, 1), else_=0)).over(partition_by=pairs.c.person).label(name)
            for name, level in (("new", THIS_WEEK), ("added", ADDED))
        ),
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
        compartment.new, compartment.added, compartment.total = int(row.new), int(row.added), int(row.total)
        compartment.letters.append(
            Letter(int(row.file_id), row.document_title or row.original_filename or "", row.fresh == THIS_WEEK)
        )
    return list(shelf.values())
