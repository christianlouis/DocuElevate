"""The number on a paper original (#1949): from the letter to the folder, and from the paper to the letter.

Whoever keeps the paper of a letter asks for a number, writes it on the sheet by hand and may note where it lies.
Typing the number into the search leads back to the letter and its place.

Papers that share folders count together (:func:`series_of`): those of a Tribe, and those of a person without one. A
number is never given twice in a series, not even after it was taken off a letter or the letter was deleted, because it
may still be written on a sheet. Gaps are fine. A person who changes Tribes gets no number twice either.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from fastapi import Request
from sqlalchemy import ColumnElement, case, exists, false, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only

from app.config import settings
from app.models import QUARANTINE_TRIBE_ID, FileRecord, PaperOriginal, PaperSeries, TribeMembership
from app.utils.tribe_scope import personal_tribe_id
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)

MAX_NUMBER = 999_999
MAX_PLACE = 200
#: How many places are offered when a letter gets one.
PLACES_OFFERED = 12
#: The series of an installation for one person, where letters have no owner.
ONE_PERSON = "all"

#: For text whose blanks are single ones. Every part is unambiguous, so a long text takes no long time.
_NUMBER = re.compile(r"(?:(?:papier|paper|nummer|number|nr|no|asn)\b\.?|#)? ?(?:(?:nr|no)\b\.?|#)? ?([0-9]+)", re.I)
#: Nobody types a paper number longer than this.
_LONGEST_TYPED = 40


class NumberTaken(Exception):
    """Another paper has this number. The text says nothing about which."""


class SeriesFull(Exception):
    """There is no number left above the highest one."""


@dataclass(frozen=True)
class PaperHit:
    """A letter that the user may see and whose paper has the number they typed."""

    file_id: int
    title: str
    number: int
    place: str


def tidy_place(value: str | None) -> str:
    """Return the place as one line."""
    return " ".join((value or "").split())[:MAX_PLACE]


def series_of(db: Session, record: FileRecord) -> str:
    """Return whose papers count together with the paper of *record*.

    That is the Tribe of the letter. A letter that lies in somebody's personal space counts with their Tribe as well when
    they are in exactly one, because both are kept in the same folders at home.
    """
    if not settings.multi_user_enabled:
        return ONE_PERSON
    target = str(record.filing_tribe_id or record.tribe_id)
    if record.owner_id is None or target not in (
        QUARANTINE_TRIBE_ID,
        personal := personal_tribe_id(str(record.owner_id), str(record.tenant_id)),
    ):
        return target
    shared = [
        str(tribe_id)
        for (tribe_id,) in db.query(TribeMembership.tribe_id).filter(
            TribeMembership.user_id == record.owner_id,
            TribeMembership.tenant_id == record.tenant_id,
            TribeMembership.tribe_id != personal,
        )
    ]
    return shared[0] if len(shared) == 1 else personal


def paper_of(db: Session, file_id: int) -> PaperOriginal | None:
    """Return the number and place of a letter's paper, or ``None``. The caller checked the access."""
    return db.query(PaperOriginal).filter(PaperOriginal.file_id == file_id).one_or_none()


def _own_numbers(record: FileRecord) -> ColumnElement[bool]:
    """Match the papers of all letters of the same owner, also of those in the trash."""
    files = FileRecord.__table__
    return PaperOriginal.file_id.in_(select(files.c.id).where(files.c.owner_id == record.owner_id))


def _highest_own(db: Session, record: FileRecord) -> int:
    if record.owner_id is None:
        return 0
    return int(db.query(func.max(PaperOriginal.number)).filter(_own_numbers(record)).scalar() or 0)


def _raise_to(db: Session, series: str, at_least: int, step: int) -> int:
    """Set the highest number of *series* to ``max(highest, at_least) + step`` and return it.

    The UPDATE locks the row until the caller commits, so of two requests at the same time the second one waits and
    counts on from the first.
    """
    highest = case((PaperSeries.last_number < at_least, at_least), else_=PaperSeries.last_number)
    count_on = (
        update(PaperSeries)
        .where(PaperSeries.series == series)
        .values(last_number=highest + step)
        .execution_options(synchronize_session=False)
    )
    if not db.execute(count_on).rowcount:
        try:
            with db.begin_nested():
                db.add(PaperSeries(series=series, last_number=0))
        except IntegrityError:
            pass  # somebody else started the series just now
        db.execute(count_on)
    return int(db.execute(select(PaperSeries.last_number).where(PaperSeries.series == series)).scalar_one())


def _is_taken(db: Session, record: FileRecord, series: str, number: int) -> bool:
    others = db.query(PaperOriginal.file_id).filter(PaperOriginal.number == number, PaperOriginal.file_id != record.id)
    if others.filter(PaperOriginal.series == series).first() is not None:
        return True
    return record.owner_id is not None and others.filter(_own_numbers(record)).first() is not None


def assign(db: Session, record: FileRecord, number: int | None = None, place: str | None = None) -> PaperOriginal:
    """Give the paper of *record* a number, or change number and place. The caller locked the record and commits.

    Args:
        db: Database session.
        record: The letter.
        number: A number that is on the paper already. ``None`` keeps the present one, or takes the next free one.
        place: Where the paper lies. ``None`` changes nothing.

    Raises:
        NumberTaken: When another paper of the Tribe or of the owner has *number*.
        SeriesFull: When no number is left above the highest one.
    """
    paper = paper_of(db, int(record.id))
    series = str(paper.series) if paper else series_of(db, record)
    if number is not None and (paper is None or paper.number != number):
        if _is_taken(db, record, series, number):
            raise NumberTaken
        _raise_to(db, series, number, 0)
    elif paper is None:
        number = _raise_to(db, series, _highest_own(db, record), 1)
        if number > MAX_NUMBER:
            raise SeriesFull
    try:
        with db.begin_nested():
            if paper is None:
                paper = PaperOriginal(file_id=record.id, series=series, number=number, place="")
                db.add(paper)
            elif number is not None and paper.number != number:
                paper.number = number
                paper.paperless_state = None
            if place is not None:
                paper.place = tidy_place(place)
    except IntegrityError as exc:
        raise NumberTaken from exc
    return paper


def remove(db: Session, record: FileRecord) -> int | None:
    """Take the number off the letter and return it. It is not given again. The caller commits."""
    paper = paper_of(db, int(record.id))
    if paper is None:
        return None
    number = int(paper.number)
    db.delete(paper)
    db.flush()
    return number


# ---------------------------------------------------------------------------
# When a letter moves
# ---------------------------------------------------------------------------


def follow_letter(db: Session, record: FileRecord) -> None:
    """After a letter moved to another space of the same people: count its number there when it is free there.

    Otherwise it stays in its old series, because it is written on the paper. The caller commits.
    """
    db.flush()
    paper = paper_of(db, int(record.id))
    if paper is None:
        return
    series = series_of(db, record)
    if series == paper.series or _is_taken(db, record, series, int(paper.number)):
        return
    _raise_to(db, series, int(paper.number), 0)
    paper.series = series
    db.flush()


def drop_foreign(db: Session, record: FileRecord) -> None:
    """After a letter was given to somebody else: forget its number unless they use the same folders.

    Number and place are about the folders of the Tribe the letter left. The caller commits.
    """
    db.flush()
    paper = paper_of(db, int(record.id))
    if paper is not None and paper.series != series_of(db, record):
        db.delete(paper)
        db.flush()


def hand_on(db: Session, old_id: int, new_id: int) -> bool:
    """Move the number from a scan to the scan that replaces it: the paper is the same. Returns whether it moved."""
    old = paper_of(db, old_id)
    if old is None or paper_of(db, new_id) is not None:
        return False
    kept = {"series": old.series, "number": old.number, "place": old.place, "paperless_state": old.paperless_state}
    db.delete(old)
    db.flush()
    db.add(PaperOriginal(file_id=new_id, **kept))
    db.flush()
    return True


# ---------------------------------------------------------------------------
# Finding
# ---------------------------------------------------------------------------


def typed_number(text: str | None) -> int | None:
    """Return the number when somebody typed nothing but a paper number: ``143``, ``#143``, ``Nr. 143``."""
    typed = " ".join((text or "").split())
    match = _NUMBER.fullmatch(typed) if len(typed) <= _LONGEST_TYPED else None
    number = int(match.group(1)) if match else 0
    return number if 0 < number <= MAX_NUMBER else None


def has_paper_number(text: str | None) -> ColumnElement[bool]:
    """Match letters whose paper has the typed number. Only for queries that are limited to the user's letters."""
    number = typed_number(text)
    if number is None:
        return false()
    return exists().where(PaperOriginal.file_id == FileRecord.id, PaperOriginal.number == number)


def find_by_number(db: Session, request: Request, text: str | None) -> list[PaperHit]:
    """Return the letters the user may see whose paper has the typed number. Mostly one; more after changing Tribes."""
    number = typed_number(text)
    if number is None:
        return []
    rows = (
        apply_owner_filter(
            db.query(FileRecord, PaperOriginal)
            .join(PaperOriginal, PaperOriginal.file_id == FileRecord.id)
            .options(load_only(FileRecord.document_title, FileRecord.original_filename)),
            request,
        )
        .filter(PaperOriginal.number == number)
        .order_by(FileRecord.id.desc())
        .limit(10)
    )
    return [
        PaperHit(int(one.id), str(one.document_title or one.original_filename or ""), number, str(paper.place))
        for one, paper in rows
    ]


def known_places(db: Session, request: Request) -> list[str]:
    """Return the places the user's papers lie at, the one used last first."""
    newest = func.max(PaperOriginal.updated_at)
    rows = (
        apply_owner_filter(
            db.query(FileRecord)
            .join(PaperOriginal, PaperOriginal.file_id == FileRecord.id)
            .with_entities(PaperOriginal.place, newest),
            request,
        )
        .filter(PaperOriginal.place != "")
        .group_by(PaperOriginal.place)
        .order_by(newest.desc(), PaperOriginal.place)
        .limit(PLACES_OFFERED)
    )
    return [str(place) for place, _ in rows]
