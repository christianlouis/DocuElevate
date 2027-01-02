"""Find letters by title, sender, amount and person, for the new interface (#1757)."""

from dataclasses import dataclass, field
from datetime import date, datetime

from fastapi import Request
from sqlalchemy import ColumnElement, and_, case, exists, false, func, or_
from sqlalchemy.orm import Session, load_only

from app.config import settings
from app.models import DocumentFact, DocumentRecipient, FileRecord, FileShare
from app.services.duplicate_check import is_held
from app.services.paper_originals import has_paper_number
from app.utils.attention_items import KIND_EMERGENCY, KIND_MAIL, visible_items
from app.utils.document_summary import build_document_summary
from app.utils.file_queries import contains_text, fulltext_match_ids, metadata_text
from app.utils.letter_questions import KIND_MISSING_PAGE, incomplete_letters
from app.utils.money import parse_money, plain_money
from app.utils.shelf import ADDED, THIS_WEEK, letters, lies_elsewhere, novelty
from app.utils.tribe_people import Person
from app.utils.user_scope import get_current_owner_id

PAGE_SIZE = 30
MAX_WORDS = 8

SHOW_NEW = "new"
SHOW_ADDED = "added"
SHOW_OPEN = "open"
SHOW_SHARED = "shared"
SHOW_SIGNED = "signed"
SHOWS = (SHOW_NEW, SHOW_ADDED, SHOW_OPEN, SHOW_SHARED, SHOW_SIGNED)
"""What a list can be limited to: letters from this week, what else came in this week, letters with an open question,
letters that lie with several people, letters that were signed electronically."""


@dataclass(frozen=True)
class OpenQuestion:
    """What the signed-in user is asked about a letter. ``item_id`` is missing for a missing page."""

    kind: str
    item_id: int | None = None

    @property
    def path(self) -> str:
        """The page that asks it."""
        return f"/attention/cards?first={self.item_id}" if self.item_id else "/attention/ask?kind=page"


@dataclass
class Found:
    """One line of the result."""

    file_id: int
    title: str
    sender: str
    people: list[Person]  # everyone it lies with; empty: it waits for a person, or lies with somebody not shown
    waiting: bool
    arrived: datetime | None
    is_new: bool = False
    question: OpenQuestion | None = None
    signature: str | None = None  # the level, see app.services.document_signatures


@dataclass
class Result:
    """One page of letters, newest first."""

    letters: list[Found]
    total: int
    page: int
    counts: dict[str, int] = field(default_factory=dict)  # one number per entry of SHOWS, and "all"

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
    return and_(FileRecord.assignment_pending.is_(False), ~is_held(), or_(own, received, passed_on))


def _lies_with_several(people: list[Person], person: Person | None) -> ColumnElement[bool]:
    """Match letters that lie with somebody besides *person*, or without one, besides their owner."""
    known = [one for one in people if one.user_id]
    if person is not None:
        others = [one for one in known if one.user_id != person.user_id]
        return lies_with(others) if others else false()
    pairs = [
        and_(FileRecord.owner_id == one.user_id, ~lies_elsewhere(), lies_with([o for o in known if o != one]))
        for one in known
    ]
    return or_(*pairs) if len(known) > 1 else false()


def _holders(db: Session, rows: list[FileRecord], people: list[Person]) -> dict[int, set[str]]:
    """Return who each letter lies with, by the same rule as :func:`lies_with`."""
    ids = [one.user_id for one in people if one.user_id]
    tribes = {tribe for one in people for tribe in one.tribe_ids}
    found = {int(row.id): {str(row.owner_id)} for row in rows if not row.assignment_pending}
    for (file_id,) in db.query(FileRecord.id).filter(FileRecord.id.in_(list(found)), lies_elsewhere()):
        found[int(file_id)].clear()
    received = db.query(DocumentRecipient.file_id, DocumentRecipient.user_id).filter(
        DocumentRecipient.file_id.in_(found),
        DocumentRecipient.user_id.in_(ids),
        DocumentRecipient.tribe_id.in_(tribes),
    )
    shareable = [int(row.id) for row in rows if int(row.id) in found and not row.is_private]
    passed_on = db.query(FileShare.file_id, FileShare.shared_with_user_id).filter(
        FileShare.file_id.in_(shareable), FileShare.shared_with_user_id.in_(ids)
    )
    for file_id, user_id in [*received, *passed_on]:
        found[int(file_id)].add(str(user_id))
    return found


def open_questions(db: Session, request: Request) -> dict[int, OpenQuestion]:
    """Return the first open question of every letter that the signed-in user is asked about."""
    owner_id = get_current_owner_id(request)
    found: dict[int, OpenQuestion] = {}
    for item in visible_items(db, owner_id, limit=None):
        if item.file_id and item.kind not in (KIND_MAIL, KIND_EMERGENCY):  # these are not about the letter
            found.setdefault(int(item.file_id), OpenQuestion(str(item.kind), int(item.id)))
    for record in incomplete_letters(db, request, owner_id):
        found.setdefault(int(record.id), OpenQuestion(KIND_MISSING_PAGE))
    return found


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
    db: Session,
    request: Request,
    people: list[Person],
    search: str = "",
    person: Person | None = None,
    page: int = 1,
    show: str = "",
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
        show: One of ``SHOWS``; anything else shows all. The numbers for all of them are in ``Result.counts``.
    """
    query = letters(db.query(FileRecord), request)
    if person is not None and person.user_id is not None:
        query = query.filter(lies_with([person]))
    # "84,20 €" is one word for people; the currency alone would match nothing.
    words = [word for word in search.split() if word not in ("€", "$", "£")][:MAX_WORDS]
    if words:
        match = and_(*(_word(db, word, people) for word in words))
        ids = fulltext_match_ids(db, request, search.strip())
        query = query.filter(or_(match, FileRecord.id.in_(ids), has_paper_number(search)))
    questions = open_questions(db, request)
    newness = novelty(db)
    limits = {
        SHOW_NEW: newness == THIS_WEEK,
        SHOW_ADDED: newness == ADDED,
        SHOW_OPEN: FileRecord.id.in_(questions),
        SHOW_SHARED: _lies_with_several(people, person),
        SHOW_SIGNED: FileRecord.signature_level.isnot(None),
    }
    numbers = query.with_entities(
        func.count(FileRecord.id), *(func.sum(case((limit, 1), else_=0)) for limit in limits.values())
    ).one()
    counts = {name: int(number or 0) for name, number in zip(("all", *limits), numbers, strict=True)}
    if show in limits:
        query = query.filter(limits[show])
    result = Result([], counts[show if show in limits else "all"], page, counts)
    result.page = min(max(page, 1), result.pages)
    columns = (
        FileRecord.owner_id,
        FileRecord.document_title,
        FileRecord.original_filename,
        FileRecord.assignment_pending,
        FileRecord.ai_metadata,
        FileRecord.created_at,
        FileRecord.is_private,
        FileRecord.signature_level,
    )
    found = (
        query.options(load_only(*columns))
        .add_columns(limits[SHOW_NEW].label("fresh"))
        .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
        .offset((result.page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
        .all()
    )
    holders = _holders(db, [row for row, _ in found], people)
    for row, fresh in found:
        result.letters.append(
            Found(
                file_id=int(row.id),
                title=str(row.document_title or row.original_filename or ""),
                sender=build_document_summary(row)["sender"] or "",
                people=[one for one in people if one.user_id in holders.get(int(row.id), ())],
                waiting=bool(row.assignment_pending),
                arrived=row.created_at,
                is_new=bool(fresh),
                question=questions.get(int(row.id)),
                signature=str(row.signature_level) if row.signature_level else None,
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
