"""Find letters by title, sender, amount and person, for the new interface (#1757)."""

from dataclasses import dataclass
from datetime import date, datetime

from fastapi import Request
from sqlalchemy import ColumnElement, and_, exists, or_
from sqlalchemy.orm import Session, load_only

from app.config import settings
from app.models import DocumentFact, DocumentRecipient, FileRecord, FileShare
from app.utils.document_summary import build_document_summary
from app.utils.file_queries import contains_text, fulltext_match_ids, metadata_text
from app.utils.money import parse_money, plain_money
from app.utils.pass_on import REASON_ADDRESSEE
from app.utils.shelf import letters, lies_elsewhere
from app.utils.tribe_people import Person

PAGE_SIZE = 30
MAX_WORDS = 8


@dataclass
class Found:
    """One line of the result."""

    file_id: int
    title: str
    sender: str
    person: Person | None  # None: waits for a person, or belongs to somebody outside the shown people
    waiting: bool
    arrived: datetime | None


@dataclass
class Result:
    """One page of letters, newest first."""

    letters: list[Found]
    total: int
    page: int

    @property
    def pages(self) -> int:
        """Number of pages, at least one."""
        return max(1, -(-self.total // PAGE_SIZE))


def lies_with(people: list[Person]) -> ColumnElement[bool]:
    """Match letters in the compartments of *people*: their own, and those passed on or delivered to them."""
    ids = [person.user_id for person in people]
    tribes = {tribe for person in people for tribe in person.tribe_ids}
    received = exists().where(
        DocumentRecipient.file_id == FileRecord.id,
        DocumentRecipient.user_id.in_(ids),
        DocumentRecipient.tribe_id.in_(tribes),
    )
    passed_on = and_(
        FileRecord.is_private.is_(False),
        exists().where(FileShare.file_id == FileRecord.id, FileShare.shared_with_user_id.in_(ids)),
    )
    own = and_(FileRecord.owner_id.in_(ids), ~lies_elsewhere())
    return and_(FileRecord.assignment_pending.is_(False), or_(own, received, passed_on))


def _addressed(db: Session, file_ids: list[int], known: dict[str | None, Person]) -> dict[int, Person]:
    """Return the first of the *known* people each letter is addressed to, for letters that are addressed to somebody."""
    rows = (
        db.query(DocumentRecipient.file_id, DocumentRecipient.user_id)
        .filter(DocumentRecipient.file_id.in_(file_ids), DocumentRecipient.reason == REASON_ADDRESSEE)
        .order_by(DocumentRecipient.id.desc())
    )
    return {int(file_id): known[user_id] for file_id, user_id in rows if user_id in known}


def _word(db: Session, word: str, people: list[Person]) -> ColumnElement[bool]:
    """Match one typed word against title, file name, sender, amount and the names of *people*."""
    places = [contains_text(FileRecord.document_title, word), contains_text(FileRecord.original_filename, word)]
    sender = metadata_text(db, "absender")
    if sender is not None:  # before PostgreSQL 16 only the full-text index knows the sender
        places.append(contains_text(sender, word))
    if not settings.enable_search:
        places.append(contains_text(FileRecord.ocr_text, word))
    money = parse_money(word)
    if money:
        cents, currency = money
        paid = exists().where(DocumentFact.file_id == FileRecord.id, DocumentFact.amount_cents == cents)
        places.append(paid)
        amount = metadata_text(db, "betrag")
        if amount is not None:
            places.append(amount == plain_money(cents, currency))
    named = [
        person
        for person in people
        if person.user_id
        and len(word) > 2
        and any(part.startswith(word.casefold()) for part in person.name.casefold().split())
    ]
    if named:
        places.append(lies_with(named))
    return or_(*places)


def find_letters(
    db: Session, request: Request, people: list[Person], search: str = "", person: Person | None = None, page: int = 1
) -> Result:
    """Return one page of the letters the signed-in user may see, newest first.

    Every word of *search* must match somewhere. Letters that the full-text index finds are added, but only inside
    what the user may see.

    Args:
        db: Database session.
        request: The current request; it decides whose letters are searched.
        people: The people whose names can be typed and shown.
        search: The typed words.
        person: Only letters in this person's compartment.
        page: First page is 1; a page behind the last one becomes the last one.
    """
    query = letters(db.query(FileRecord), request)
    if person is not None and person.user_id is not None:
        query = query.filter(lies_with([person]))
    # "84,20 €" is one word for people; the currency alone would match nothing.
    words = [word for word in search.split() if word not in ("€", "$", "£")][:MAX_WORDS]
    if words:
        match = and_(*(_word(db, word, people) for word in words))
        ids = fulltext_match_ids(db, request, search.strip())
        query = query.filter(or_(match, FileRecord.id.in_(ids)) if ids else match)
    total = query.count()
    result = Result([], total, page)
    result.page = min(max(page, 1), result.pages)
    columns = (
        FileRecord.owner_id,
        FileRecord.document_title,
        FileRecord.original_filename,
        FileRecord.assignment_pending,
        FileRecord.ai_metadata,
        FileRecord.created_at,
    )
    rows = (
        query.options(load_only(*columns))
        .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
        .offset((result.page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
        .all()
    )
    by_id = {one.user_id: one for one in people}
    addressed = _addressed(db, [int(row.id) for row in rows], by_id)
    for row in rows:
        result.letters.append(
            Found(
                file_id=int(row.id),
                title=str(row.document_title or row.original_filename or ""),
                sender=build_document_summary(row)["sender"] or "",
                person=None if row.assignment_pending else addressed.get(int(row.id)) or by_id.get(row.owner_id),
                waiting=bool(row.assignment_pending),
                arrived=row.created_at,
            )
        )
    return result


def period(arrived: datetime | None, today: date) -> str:
    """Return the heading a letter stands under: ``today``, ``week`` or its year."""
    if arrived is None:
        return ""
    days = (today - arrived.date()).days
    if days <= 0:
        return "today"
    return "week" if days < 7 else str(arrived.year)
