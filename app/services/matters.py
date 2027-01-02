"""Matters (#1934, #1936): link the letters of one person that share a number, ask once when that is not certain.

:mod:`app.utils.matter_rules` decides, this module reads and writes.  A matter has one owner and only links letters of
that owner; a letter is in one matter at most.  What a person decided is never changed by a rule.  No AI is used.  The
callers commit.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from fastapi import Request
from sqlalchemy import exists, func, select, text
from sqlalchemy.orm import Query, Session, aliased, load_only

from app.config import settings
from app.models import (
    AttentionItem,
    Contract,
    DocumentFact,
    DocumentReference,
    FileRecord,
    LetterDraft,
    LetterProof,
    Matter,
    MatterDocument,
    SentLetter,
)
from app.utils.contracts import HIDDEN_STATUSES, provider_key
from app.utils.matter_rules import (
    ASK,
    COPY,
    JOIN,
    NONE,
    START,
    Decision,
    Letter,
    Reference,
    decide,
    is_quiet,
    known_references,
    lasting_keys,
    lists_other_letters,
    may_hint,
    number_key,
    references,
)
from app.utils.paperless_fields import document_date
from app.utils.protection import clean_value, metadata_of
from app.utils.token_scopes import is_limited_token
from app.utils.user_scope import apply_owner_filter, get_current_owner_id

logger = logging.getLogger(__name__)

OPEN = "open"
WAITING = "waiting"
DONE = "done"
STATES = (OPEN, WAITING, DONE)
LINKED = "linked"
REJECTED = "rejected"
BY_RULE = "rule"
BY_USER = "user"
REF_REFUSED = "refused"
REF_WAITING = "waiting"
#: How many questions about matters one person has open at most.
MAX_QUESTIONS = 5
#: How many matters one question offers to choose from.
MAX_CHOICES = 3
MAX_TITLE = 300
#: "Wait for a reply" suggests a day this far ahead.
WAIT_DAYS = 14
#: States of a posted letter that was handed over to the letter service.
_SENT_STATES = ("sending", "unclear", "accepted", "held", "sent")


@dataclass
class Outcome:
    """What :func:`attach` did, for counting and for the tests."""

    do: str
    matter_id: int | None = None


# ---------------------------------------------------------------------------
# Reading letters
# ---------------------------------------------------------------------------


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def is_same(column: Any, value: Any) -> Any:
    """Compare a column that may be empty, such as the owner."""
    return column.is_(None) if value is None else column == value


def lock_owner(db: Session, owner_id: str | None) -> None:
    """Let the letters of one person go one after the other until the transaction ends.

    The letters of one stack are processed side by side; without this, two of them could miss each other. SQLite has
    one writer at a time anyway.
    """
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"matters:{owner_id or ''}"})


def _has_parts() -> Any:
    """Whether a document is a stack that was split: its letters are documents of their own (#1355)."""
    part = aliased(FileRecord)
    return exists().where(part.split_parent_id == FileRecord.id)


def takes_part(db: Session, record: FileRecord) -> bool:
    """Whether a document may be in a matter.

    Not a copy, a replaced document, one in the trash, one whose person is not known, or a stack that was split.
    """
    if record.is_duplicate or record.superseded_by_id or record.deleted_at is not None or record.assignment_pending:
        return False
    return db.query(FileRecord.id).filter(FileRecord.id == record.id, _has_parts()).first() is None


def _retire_stack(db: Session, stack_id: int) -> None:
    """Take a stack out of the matters once its letters are documents of their own; a person's choice stays."""
    db.query(DocumentReference).filter(
        DocumentReference.file_id == stack_id, func.coalesce(DocumentReference.state, "") != REF_REFUSED
    ).delete(synchronize_session="fetch")
    db.query(MatterDocument).filter(MatterDocument.file_id == stack_id, MatterDocument.source == BY_RULE).delete(
        synchronize_session="fetch"
    )
    _withdraw_question(db, stack_id)


def direction_of(db: Session, file_id: int) -> str:
    """Return ``out`` for a letter that was written here (#1943) or posted, from here or by hand, else ``in``."""
    for column in (LetterDraft.filed_file_id, LetterProof.file_id):
        if db.query(column).filter(column == file_id).first() is not None:
            return "out"
    sent = db.query(SentLetter.id).filter(
        SentLetter.file_id == file_id, SentLetter.is_test.is_(False), SentLetter.status.in_(_SENT_STATES)
    )
    return "out" if sent.first() is not None else "in"


def counterparty_of(metadata: dict[str, Any], direction: str = "in") -> str:
    """Return the other side: the sender of an incoming letter, the recipient of an outgoing one."""
    keys = ("empfaenger",) if direction == "out" else ("correspondent", "absender")
    for key in keys:
        value = clean_value(metadata.get(key))
        if value and value.lower() != "unknown":
            return value[:200]
    return ""


def letter_day(record: FileRecord, metadata: dict[str, Any] | None = None) -> dt.date | None:
    """Return the date on the letter, or the day it came in."""
    try:
        value = document_date(metadata if metadata is not None else metadata_of(record))
        if value:
            return dt.date.fromisoformat(value)
    except ValueError:
        pass
    return record.created_at.date() if record.created_at else None


def _amounts(db: Session, file_ids: Iterable[int]) -> dict[int, frozenset[tuple[str, int]]]:
    found: dict[int, set[tuple[str, int]]] = defaultdict(set)
    rows = db.query(DocumentFact.file_id, DocumentFact.currency, DocumentFact.amount_cents).filter(
        DocumentFact.file_id.in_(list(file_ids)), DocumentFact.amount_cents.isnot(None)
    )
    for file_id, currency, cents in rows:
        found[int(file_id)].add((str(currency or "EUR"), int(cents)))
    return {file_id: frozenset(values) for file_id, values in found.items()}


def _document_type(metadata: dict[str, Any]) -> str:
    return (clean_value(metadata.get("document_type")) or "").lower()


def _find_references(db: Session, record: FileRecord, content: str) -> list[Reference]:
    """Return the numbers of a letter that may link, by label and by the numbers of earlier letters."""
    known = (
        db.query(DocumentReference.value_key, DocumentReference.kind)
        .filter(is_same(DocumentReference.owner_id, record.owner_id), DocumentReference.file_id != record.id)
        .distinct()
        .all()
        if content
        else []
    )
    found: dict[str, Reference] = {}
    for reference in [*references(content), *known_references(content, [(row[0], row[1]) for row in known])]:
        found.setdefault(reference.key, reference)
    lasting = set(lasting_keys(content))
    lasting |= {
        number_key(key)
        for (key,) in db.query(Contract.reference_key).filter(
            is_same(Contract.owner_id, record.owner_id),
            Contract.reference_key.isnot(None),
            Contract.status.notin_(HIDDEN_STATUSES),
        )
    }
    return [reference for key, reference in found.items() if key not in lasting]


def _store_references(db: Session, record: FileRecord, letter: Letter, found: list[Reference]) -> None:
    """Replace the stored numbers of a letter; what a person refused stays refused."""
    rows = {
        str(row.value_key): row
        for row in db.query(DocumentReference).filter(DocumentReference.file_id == record.id).all()
    }
    for reference in found:
        row = rows.pop(reference.key, None)
        if row is None:
            row = DocumentReference(file_id=record.id, value_key=reference.key)
            db.add(row)
        row.owner_id = record.owner_id
        row.kind = reference.kind
        row.value = reference.value[:200]
        row.counterparty = letter.counterparty or None
        row.letter_date = letter.day
        if row.state == REF_WAITING:
            row.state = None
    for row in rows.values():
        if row.state != REF_REFUSED:
            db.delete(row)
    db.flush()


def _refused_keys(db: Session, owner_id: str | None, keys: Iterable[str], counterparty_key: str) -> set[str]:
    """Return the numbers that a person refused for a letter of this counterparty."""
    rows = db.query(DocumentReference.value_key, DocumentReference.counterparty).filter(
        is_same(DocumentReference.owner_id, owner_id),
        DocumentReference.value_key.in_(list(keys)),
        DocumentReference.state == REF_REFUSED,
    )
    return {str(key) for key, name in rows if provider_key(name) == counterparty_key}


def _earlier_letters(db: Session, record: FileRecord, keys: Iterable[str]) -> list[Letter]:
    """Return the owner's other letters that carry one of *keys*, except those a person keeps out of matters."""
    rows = (
        db.query(DocumentReference, FileRecord)
        .join(FileRecord, FileRecord.id == DocumentReference.file_id)
        .options(load_only(FileRecord.id, FileRecord.ai_metadata, FileRecord.created_at))
        .filter(
            is_same(DocumentReference.owner_id, record.owner_id),
            is_same(FileRecord.owner_id, record.owner_id),
            DocumentReference.value_key.in_(list(keys)),
            func.coalesce(DocumentReference.state, "") != REF_REFUSED,
            FileRecord.id != record.id,
            FileRecord.is_duplicate.is_(False),
            FileRecord.superseded_by_id.is_(None),
            FileRecord.assignment_pending.is_(False),
            ~_has_parts(),
        )
        .all()
    )
    numbers: dict[int, list[tuple[str, str]]] = defaultdict(list)
    letters: dict[int, Letter] = {}
    for reference, other in rows:
        file_id = int(other.id)
        numbers[file_id].append((str(reference.value_key), str(reference.kind)))
        letters[file_id] = Letter(
            id=file_id,
            counterparty=str(reference.counterparty or ""),
            day=reference.letter_date,
            kind=_document_type(metadata_of(other)),
        )
    if not letters:
        return []
    amounts = _amounts(db, letters)
    matters: dict[int, int] = {}
    kept_out: set[int] = set()
    for link in db.query(MatterDocument).filter(MatterDocument.file_id.in_(list(letters))):
        if link.status == LINKED:
            matters[int(link.file_id)] = int(link.matter_id)
        elif link.source == BY_USER:
            kept_out.add(int(link.file_id))
    return [
        replace(
            letter,
            numbers=tuple(numbers[file_id]),
            amounts=amounts.get(file_id, frozenset()),
            matter_id=matters.get(file_id),
        )
        for file_id, letter in letters.items()
        if file_id in matters or file_id not in kept_out
    ]


# ---------------------------------------------------------------------------
# What a new letter does
# ---------------------------------------------------------------------------


def attach(
    db: Session,
    record: FileRecord,
    metadata: dict[str, Any] | None = None,
    content: str | None = None,
    *,
    lock: bool = True,
) -> Outcome:
    """Store the numbers of a letter and link it to its matter, or ask the person once.

    Safe to repeat: a letter that is in a matter stays there, and what a person decided is left alone.

    Args:
        db: Database session; the caller commits.
        record: The letter.
        metadata: Its details when they are not stored with it yet.
        content: Its text when it is not stored with it yet.
        lock: ``False`` for a trial run, which must not hold up new letters.
    """
    if not takes_part(db, record):
        return Outcome(NONE)
    if lock:
        lock_owner(db, record.owner_id)
    if record.split_parent_id:
        _retire_stack(db, int(record.split_parent_id))
    metadata = metadata_of(record) if metadata is None else metadata
    content = str(record.ocr_text or "") if content is None else content
    direction = direction_of(db, int(record.id))
    letter = Letter(
        id=int(record.id),
        counterparty=counterparty_of(metadata, direction),
        day=letter_day(record, metadata),
        kind=_document_type(metadata),
        amounts=_amounts(db, [int(record.id)]).get(int(record.id), frozenset()),
    )
    lists = lists_other_letters(letter.kind, clean_value(metadata.get("title")))
    found = [] if lists else _find_references(db, record, content)
    refused = _refused_keys(db, record.owner_id, [r.key for r in found], letter.counterparty_key)
    letter = replace(letter, numbers=tuple((r.key, r.kind) for r in found if r.key not in refused))

    links = db.query(MatterDocument).filter(MatterDocument.file_id == record.id).all()
    linked = next((link for link in links if link.status == LINKED), None)
    settled = linked is not None or any(link.source == BY_USER for link in links)
    decision = Decision(NONE)
    if letter.numbers and not settled:
        decision = decide(letter, _earlier_letters(db, record, [key for key, _ in letter.numbers]), content)
    # A copy keeps no numbers, so that a later letter finds the first scan only.
    _store_references(db, record, letter, [] if decision.do == COPY else found)

    if decision.do == ASK:
        _ask(db, record, decision)
        return Outcome(ASK)
    if not settled:
        _withdraw_question(db, int(record.id))
    if decision.do not in (START, JOIN):
        return Outcome(decision.do, int(linked.matter_id) if linked else None)

    reason = {"rule": decision.rule, "numbers": [r.value for r in found if r.key in decision.keys]}
    if decision.do == JOIN:
        matter = db.get(Matter, decision.matters[0])
    else:
        printed = next((r.value for r in found if r.key in decision.keys), "")
        matter = _create(db, record.owner_id, letter.counterparty, f"{letter.counterparty}, {printed}")
    if matter is None:
        return Outcome(NONE)
    inside = {int(fid) for (fid,) in _linked_ids(db, int(matter.id))}
    for file_id in decision.letters:
        if file_id not in inside:
            _link(db, matter, file_id, source=BY_RULE, reason=reason)
    _link(db, matter, int(record.id), source=BY_RULE, reason=reason, direction=direction)
    _wake(matter, direction, letter.day)
    return Outcome(decision.do, int(matter.id))


def attach_safely(db: Session, record: FileRecord, metadata: dict[str, Any] | None = None) -> None:
    """Run :func:`attach` inside the caller's work and never let it stop that work."""
    try:
        with db.begin_nested():
            attach(db, record, metadata)
    except Exception as exc:  # noqa: BLE001 - matters are optional
        logger.warning("Could not look for the matter of file %s (%s)", record.id, type(exc).__name__)


def follow_owner(db: Session, record: FileRecord) -> None:
    """After a letter got another owner: take it out of the old owner's matter and look for one of the new owner.

    Also for a letter whose person was not known until now. The caller commits.
    """
    db.flush()
    others = select(Matter.id).where(
        Matter.owner_id.isnot(None)
        if record.owner_id is None
        else func.coalesce(Matter.owner_id, "") != record.owner_id
    )
    db.query(MatterDocument).filter(MatterDocument.file_id == record.id, MatterDocument.matter_id.in_(others)).delete(
        synchronize_session="fetch"
    )
    db.query(DocumentReference).filter(
        DocumentReference.file_id == record.id,
        func.coalesce(DocumentReference.owner_id, "") != (record.owner_id or ""),
    ).delete(synchronize_session="fetch")
    _withdraw_question(db, int(record.id))
    attach_safely(db, record)


# ---------------------------------------------------------------------------
# Writing matters
# ---------------------------------------------------------------------------


def _create(db: Session, owner_id: str | None, counterparty: str, title: str, source: str = BY_RULE) -> Matter:
    matter = Matter(
        owner_id=owner_id,
        title=title[:MAX_TITLE],
        title_source=source,
        counterparty=counterparty or None,
        counterparty_key=provider_key(counterparty) or None,
        state=OPEN,
        state_source=BY_RULE,
        state_at=_now(),
    )
    db.add(matter)
    db.flush()
    return matter


def _linked_ids(db: Session, matter_id: int) -> Query:
    return db.query(MatterDocument.file_id).filter(
        MatterDocument.matter_id == matter_id, MatterDocument.status == LINKED
    )


def _link(
    db: Session,
    matter: Matter,
    file_id: int,
    *,
    source: str,
    reason: dict[str, Any] | None = None,
    direction: str | None = None,
) -> None:
    """Put a letter that is in no matter into *matter*."""
    row = (
        db.query(MatterDocument)
        .filter(MatterDocument.matter_id == matter.id, MatterDocument.file_id == file_id)
        .first()
    )
    if row is None:
        row = MatterDocument(matter_id=matter.id, file_id=file_id)
        db.add(row)
    row.status = LINKED
    row.source = source
    row.reason = json.dumps(reason, ensure_ascii=False) if reason else None
    row.direction = direction or direction_of(db, file_id)
    row.decided_at = _now()
    db.flush()


def set_state(matter: Matter, state: str, *, source: str, reason: str | None = None) -> None:
    """Change the state and note who did it, so that it can be shown and undone."""
    matter.state = state
    matter.state_source = source
    matter.state_at = _now()
    matter.done_reason = reason if state == DONE else None
    if state != WAITING:
        matter.waiting_until = None


def _wake(matter: Matter, direction: str, day: dt.date | None) -> None:
    """A new letter opens a matter that is done and ends the waiting; one from long ago, or an own reply, does not."""
    if is_quiet(day, dt.date.today()):
        return
    if matter.state == DONE or (matter.state == WAITING and direction == "in"):
        set_state(matter, OPEN, source=BY_RULE)
    elif matter.state == OPEN and direction == "in":
        matter.waiting_until = None  # the reply came after all, only late


def linked_matter(db: Session, file_id: int) -> Matter | None:
    """Return the matter a letter is in."""
    return (
        db.query(Matter)
        .join(MatterDocument, MatterDocument.matter_id == Matter.id)
        .filter(MatterDocument.file_id == file_id, MatterDocument.status == LINKED)
        .first()
    )


def follow_sending(db: Session, record: FileRecord) -> None:
    """After a letter was posted, or turned out not to be: correct its direction, and look for its matter (#1945).

    Its recipient is the other side now, so a letter that is in no matter may share a number with an earlier one. Safe
    to repeat. The caller commits.
    """
    db.flush()
    direction = direction_of(db, int(record.id))
    db.query(MatterDocument).filter(MatterDocument.file_id == record.id, MatterDocument.direction != direction).update(
        {MatterDocument.direction: direction}, synchronize_session="fetch"
    )
    if direction == "out" and linked_matter(db, int(record.id)) is None:
        attach_safely(db, record)


def ask_again_on(sent: Iterable[dt.date | None], today: dt.date) -> dt.date:
    """Return the day to suggest for asking again: counted from the last posting, or from today once that is over."""
    last = max((day for day in sent if day is not None), default=today)
    day = last + dt.timedelta(days=WAIT_DAYS)
    return day if day > today else today + dt.timedelta(days=WAIT_DAYS)


def wait_for_reply(db: Session, record: FileRecord, until: dt.date) -> Matter:
    """A person waits for the reply to a letter. A letter without a matter starts one of its own (#1938)."""
    matter = linked_matter(db, int(record.id))
    if matter is None:
        # Posting it made the recipient the other side, so its numbers are stored again under that name.
        attach(db, record)
        matter = linked_matter(db, int(record.id))
    if matter is None:
        counterparty = counterparty_of(metadata_of(record), direction_of(db, int(record.id)))
        name = str(record.document_title or record.original_filename or f"#{record.id}")
        matter = _create(db, record.owner_id, counterparty, name)
        move(db, record, matter)
    set_state(matter, WAITING, source=BY_USER)
    matter.waiting_until = until
    return matter


def take_out(db: Session, record: FileRecord) -> bool:
    """A person takes a letter out of its matter; no rule puts it into one again. Returns whether it was in one."""
    _withdraw_question(db, int(record.id))
    row = db.query(MatterDocument).filter(MatterDocument.file_id == record.id, MatterDocument.status == LINKED).first()
    if row is None:
        return False
    row.status = REJECTED
    row.source = BY_USER
    row.decided_at = _now()
    db.flush()
    return True


def move(db: Session, record: FileRecord, matter: Matter) -> None:
    """A person puts a letter into *matter*, out of the one it was in. Both belong to the same owner."""
    if record.owner_id != matter.owner_id:
        raise ValueError("A matter only holds letters of its owner")
    current = linked_matter(db, int(record.id))
    if current is None or current.id != matter.id:
        take_out(db, record)
    else:
        _withdraw_question(db, int(record.id))
    direction = direction_of(db, int(record.id))
    _link(db, matter, int(record.id), source=BY_USER, reason={"rule": "person"}, direction=direction)
    if current is None or current.id != matter.id:
        _wake(matter, direction, letter_day(record))


def bring_together(db: Session, record: FileRecord, other: FileRecord) -> Matter:
    """A person says that two letters belong together: start a matter, join one, or put their two matters together."""
    if record.owner_id != other.owner_id:
        raise ValueError("A matter only holds letters of its owner")
    mine, theirs = linked_matter(db, int(record.id)), linked_matter(db, int(other.id))
    if theirs is None and mine is None:
        metadata = metadata_of(other)
        name = str(other.document_title or other.original_filename or f"#{other.id}")
        counterparty = counterparty_of(metadata, direction_of(db, int(other.id)))
        theirs = _create(db, record.owner_id, counterparty, name)
        move(db, other, theirs)
        move(db, record, theirs)
        return theirs
    if theirs is None and mine is not None:
        move(db, other, mine)
        move(db, record, mine)
        return mine
    assert theirs is not None  # noqa: S101 - for the type checker
    if mine is not None and mine.id != theirs.id:
        merge(db, theirs, mine)
    move(db, record, theirs)
    return theirs


def merge(db: Session, keep: Matter, other: Matter) -> None:
    """Move the letters of *other* into *keep* and delete *other*. Only ever for a person, never by a rule."""
    have = {int(row.file_id): row for row in db.query(MatterDocument).filter(MatterDocument.matter_id == keep.id)}
    moving = db.query(MatterDocument).filter(MatterDocument.matter_id == other.id).all()
    for row in moving:
        known = have.get(int(row.file_id))
        if known is None:
            row.matter_id = keep.id
            continue
        if row.status == LINKED:
            values = (row.source, row.reason, row.direction, row.decided_at)
            db.delete(row)
            db.flush()  # a letter may be linked once only
            known.status = LINKED
            known.source, known.reason, known.direction, known.decided_at = values
        else:
            db.delete(row)
    if keep.state == DONE and other.state != DONE:
        set_state(keep, OPEN, source=BY_RULE)
    db.flush()
    db.delete(other)
    db.flush()


# ---------------------------------------------------------------------------
# The question
# ---------------------------------------------------------------------------


def _ask(db: Session, record: FileRecord, decision: Decision) -> None:
    """Ask once whether the letter belongs to the earlier one; with five open questions it waits for its turn."""
    from app.utils.attention_items import KIND_MATTER, STATE_OPEN, produce_matter

    already = db.query(func.count(AttentionItem.id)).filter(
        AttentionItem.kind == KIND_MATTER,
        is_same(AttentionItem.owner_id, record.owner_id),
        AttentionItem.file_id != record.id,
        AttentionItem.state == STATE_OPEN,
    )
    if (already.scalar() or 0) >= MAX_QUESTIONS:
        db.query(DocumentReference).filter(
            DocumentReference.file_id == record.id, DocumentReference.value_key.in_(decision.keys)
        ).update({DocumentReference.state: REF_WAITING}, synchronize_session="fetch")
        return
    choices = list(decision.matters)
    produce_matter(
        db,
        record,
        {
            "rule": decision.rule,
            "keys": sorted(decision.keys),
            "other": max(decision.letters),
            "matters": choices[-MAX_CHOICES:] if len(choices) > 1 else [],
        },
    )


def _withdraw_question(db: Session, file_id: int) -> None:
    from app.utils.attention_items import KIND_MATTER, STATE_OBSOLETE, close_for_file

    close_for_file(db, KIND_MATTER, file_id, state=STATE_OBSOLETE)


def refuse(db: Session, record: FileRecord, keys: Iterable[str]) -> None:
    """A person said no: these numbers never link a letter of this sender by themselves again."""
    db.query(DocumentReference).filter(
        DocumentReference.file_id == record.id, DocumentReference.value_key.in_(list(keys))
    ).update({DocumentReference.state: REF_REFUSED}, synchronize_session="fetch")


# ---------------------------------------------------------------------------
# Once a day
# ---------------------------------------------------------------------------


def ask_waiting(db: Session) -> int:
    """Look again at the letters whose question had to wait. Commits per letter; returns how many it looked at."""
    ids = [
        int(file_id)
        for (file_id,) in db.query(DocumentReference.file_id)
        .filter(DocumentReference.state == REF_WAITING)
        .distinct()
        .order_by(DocumentReference.file_id)
    ]
    for file_id in ids:
        record = db.get(FileRecord, file_id)
        if record is not None:
            attach(db, record)
        db.commit()
    return len(ids)


def last_days(db: Session, matter_ids: Iterable[int]) -> dict[int, dt.date]:
    """Return the date of the newest letter of each matter."""
    rows = (
        db.query(MatterDocument.matter_id, FileRecord)
        .join(FileRecord, FileRecord.id == MatterDocument.file_id)
        .options(load_only(FileRecord.id, FileRecord.ai_metadata, FileRecord.created_at))
        .filter(MatterDocument.matter_id.in_(list(matter_ids)), MatterDocument.status == LINKED)
    )
    found: dict[int, dt.date] = {}
    for matter_id, record in rows:
        day = letter_day(record)
        if day is not None:
            found[int(matter_id)] = max(day, found.get(int(matter_id), day))
    return found


def close_quiet(db: Session, today: dt.date | None = None) -> int:
    """Set open matters to done after 90 days without a letter and without an open date. The caller commits.

    Never from ``waiting``.  A matter that a person opened again gets another 90 days from that moment, and one whose
    reply did not arrive 90 days from the day it was expected.
    """
    today = today or dt.date.today()
    matters = {int(matter.id): matter for matter in db.query(Matter).filter(Matter.state == OPEN)}
    if not matters:
        return 0
    from app.services.payment_reminders import replaced_payments

    replaced = replaced_payments(db, matter_ids=matters)
    busy = {
        int(matter_id)
        for matter_id, fact_id in db.query(MatterDocument.matter_id, DocumentFact.id)
        .join(FileRecord, FileRecord.id == MatterDocument.file_id)
        .join(DocumentFact, DocumentFact.file_id == FileRecord.id)
        .filter(MatterDocument.status == LINKED, DocumentFact.status == "open")
        if fact_id not in replaced
    }
    closed = 0
    for matter_id, day in last_days(db, matters).items():
        matter = matters[matter_id]
        if matter.state_source == BY_USER and matter.state_at:
            since = max(day, matter.state_at.date())
        else:
            since = day
        if matter.waiting_until:
            since = max(since, matter.waiting_until)
        if matter_id not in busy and is_quiet(since, today):
            set_state(matter, DONE, source=BY_RULE, reason="quiet")
            closed += 1
    return closed


def drop_empty(db: Session) -> int:
    """Delete matters without any letter, such as after their letters were deleted. The caller commits."""
    used = select(MatterDocument.matter_id)
    old = _now() - dt.timedelta(days=1)
    return int(
        db.query(Matter).filter(Matter.id.notin_(used), Matter.created_at < old).delete(synchronize_session=False)
    )


# ---------------------------------------------------------------------------
# Who sees what
# ---------------------------------------------------------------------------


def is_own(request: Request, owner_id: str | None) -> bool:
    """Whether the caller is the person a matter or letter belongs to; without accounts there is only one person."""
    if not settings.multi_user_enabled:
        return True
    caller = get_current_owner_id(request)
    return caller is not None and caller == owner_id


def visible_matters(db: Session, request: Request) -> Query:
    """Return the matters the caller may see: their own, and others only when they may see every letter in them.

    One hidden letter hides the whole matter with its title, state and count. A token that may not see every document
    of its owner is treated like somebody else. A matter without letters is not shown.
    """
    links = db.query(MatterDocument.matter_id).filter(MatterDocument.status == LINKED)
    seen = apply_owner_filter(db.query(FileRecord.id), request)
    hidden = links.filter(MatterDocument.file_id.notin_(seen))
    complete = Matter.id.notin_(hidden)
    query = db.query(Matter).filter(Matter.id.in_(links))
    if is_limited_token(request):
        return query.filter(complete)
    if not settings.multi_user_enabled:
        return query
    return query.filter((Matter.owner_id == get_current_owner_id(request)) | complete)


def hint_for(db: Session, record: FileRecord) -> Matter | None:
    """Return a matter of the same sender whose last letter is at most 90 days away. Nothing more than a hint."""
    letter = Letter(
        id=int(record.id),
        counterparty=counterparty_of(metadata_of(record), direction_of(db, int(record.id))),
        day=letter_day(record),
    )
    if not letter.counterparty_key or not takes_part(db, record):
        return None
    refused = db.query(MatterDocument.matter_id).filter(MatterDocument.file_id == record.id)
    matters = {
        int(matter.id): matter
        for matter in db.query(Matter).filter(
            is_same(Matter.owner_id, record.owner_id),
            Matter.counterparty_key == letter.counterparty_key,
            Matter.id.notin_(refused),
        )
    }
    near = [
        (day, matter_id)
        for matter_id, day in last_days(db, matters).items()
        if may_hint(letter, letter.counterparty_key, day)
    ]
    return matters[max(near)[1]] if near else None


# ---------------------------------------------------------------------------
# Older letters
# ---------------------------------------------------------------------------


def link_older(db: Session, owner_id: str | None, *, since: dt.date | None, apply: bool) -> dict[str, Any]:
    """Go through the letters a person already has, oldest first. Reads the stored text only, so it costs no AI calls.

    Without *apply* everything is rolled back in the end and only the counts remain. With it every letter is committed
    on its own, so a run that stops can simply be started again. *since* is about the date on the letter; one without a
    date counts from the day it came in.
    """
    query = db.query(FileRecord.id, FileRecord.ai_metadata, FileRecord.created_at).filter(
        is_same(FileRecord.owner_id, owner_id),
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_by_id.is_(None),
        FileRecord.assignment_pending.is_(False),
        FileRecord.ocr_text.isnot(None),
        FileRecord.ocr_text != "",
    )
    days = sorted((letter_day(row) or dt.date.min, int(row.id)) for row in query)
    if since is not None:
        days = [(day, file_id) for day, file_id in days if day >= since]
    counts = dict.fromkeys((NONE, COPY, START, JOIN, ASK), 0)
    touched: list[int] = []
    for _, file_id in days:
        record = db.get(FileRecord, file_id)
        if record is None:
            continue
        outcome = attach(db, record, lock=apply)
        counts[outcome.do] += 1
        if outcome.do in (START, JOIN) and outcome.matter_id is not None:
            touched.append(outcome.matter_id)
        db.flush()
        if apply:
            db.commit()
        db.expunge(record)  # the texts are large
    matters = []
    for matter_id in dict.fromkeys(touched):
        matter = db.get(Matter, matter_id)
        if matter is not None:
            letters = sorted(int(fid) for (fid,) in _linked_ids(db, matter_id))
            matters.append({"id": matter_id, "title": matter.title, "letters": letters})
    if not apply:
        db.rollback()
    return {"dry_run": not apply, "letters": len(days), "counts": counts, "matters": matters}
