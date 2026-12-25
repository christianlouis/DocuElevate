"""Hints about regular mail that did not arrive (#1947): the daily check and the answers of the owner.

The rules are in :mod:`app.utils.regular_rules`. Only a person's own documents count, and only that person sees the
hint. A gap is asked about once, and a second time when the answer was that the letter is still coming.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import Query, Session

from app.models import Contract, FileRecord, RegularMailHint
from app.utils.attention_items import is_sensitive
from app.utils.contracts import OPEN_STATUSES
from app.utils.fact_reminders import instance_now
from app.utils.i18n import format_date, translate
from app.utils.protection import metadata_of
from app.utils.regular_rules import RHYTHMS, Letter, Missing, is_explained, missing_letters, read_letter

logger = logging.getLogger(__name__)

OPEN = "open"
LATER = "later"
SKIPPED = "skipped"
ENDED = "ended"
ARRIVED = "arrived"

#: "It is still coming" brings the question back after this long, once.
ASK_AGAIN_DAYS = 30
MAX_ASKED = 2
#: What an answer does. ``undo`` takes back the last one, ``watch`` takes back that a series has ended.
ANSWERS = {"later": LATER, "skip": SKIPPED, "end": ENDED, "undo": OPEN, "watch": SKIPPED}
_BATCH = 500


def hints_of(db: Session, owner_id: str | None) -> Query:
    """Return the hints of one person; without sign-in those that belong to nobody."""
    mine = RegularMailHint.owner_id.is_(None) if owner_id is None else RegularMailHint.owner_id == owner_id
    return db.query(RegularMailHint).filter(mine)


def _letters(db: Session, owner_id: str | None) -> list[Letter]:
    """Read the stored details of all documents of one person, without the text of the documents."""
    mine = FileRecord.owner_id.is_(None) if owner_id is None else FileRecord.owner_id == owner_id
    rows = (
        db.query(FileRecord.id, FileRecord.ai_metadata, FileRecord.created_at)
        .filter(mine, FileRecord.deleted_at.is_(None), FileRecord.ai_metadata.isnot(None))
        .yield_per(_BATCH)
    )
    letters = []
    for row in rows:
        metadata = metadata_of(row)
        if metadata and row.created_at:
            letters.append(read_letter(int(row.id), metadata, row.created_at.date()))
    return letters


def _ended_senders(db: Session, owner_id: str | None) -> set[str]:
    """Return the senders whose contracts have all ended."""
    mine = Contract.owner_id.is_(None) if owner_id is None else Contract.owner_id == owner_id
    states: dict[str, set[str]] = defaultdict(set)
    for sender_key, status in db.query(Contract.provider_key, Contract.status).filter(mine):
        states[sender_key].add(status)
    return {key for key, found in states.items() if "ended" in found and not found & set(OPEN_STATUSES)}


def _settle(db: Session, hint: RegularMailHint, letters: dict[int, Letter], ended: set[str]) -> None:
    """Take a hint away that has no reason any more, and bring one back whose time has come."""
    last = letters.get(int(hint.file_id)) if hint.file_id else None
    if last is None or last.sender_key != hint.sender_key or last.kind_key != hint.kind_key:
        # The letter was deleted or its details were corrected.
        if hint.state == ENDED:
            hint.file_id, hint.title = None, ""
        else:
            db.delete(hint)
        return
    hint.sender, hint.title = last.sender, last.title
    if hint.state in (OPEN, LATER) and (
        last.sender_key in ended or is_explained(last, hint.expected_on, str(hint.rhythm), list(letters.values()))
    ):
        hint.state = ARRIVED


def _ask(db: Session, owner_id: str | None, hint: RegularMailHint | None, found: Missing) -> bool:
    """Store a new gap unless its owner was asked about it before or has ended the series."""
    if hint is not None and (hint.state == ENDED or hint.last_day >= found.last.day):
        return False
    if hint is None:
        sender_key, kind_key = found.key
        hint = RegularMailHint(owner_id=owner_id, sender_key=sender_key, kind_key=kind_key)
        db.add(hint)
    hint.file_id, hint.sender, hint.title = found.last.file_id, found.last.sender, found.last.title
    hint.rhythm, hint.last_day, hint.expected_on = found.rhythm, found.last.day, found.expected
    hint.state, hint.asked, hint.ask_again_on, hint.mailed_on = OPEN, 1, None, None
    return True


def check_owner(db: Session, owner_id: str | None, today: dt.date) -> int:
    """Bring the hints of one person up to date and return how many are new. Safe to repeat. Does not commit."""
    letters = _letters(db, owner_id)
    ended = _ended_senders(db, owner_id)
    by_id = {letter.file_id: letter for letter in letters if letter.day <= today}
    for hint in hints_of(db, owner_id).all():
        _settle(db, hint, by_id, ended)
        if hint.state == LATER and hint.ask_again_on and hint.ask_again_on <= today:
            hint.state, hint.ask_again_on, hint.mailed_on = OPEN, None, None
            hint.asked += 1
    db.flush()
    hints = {(hint.sender_key, hint.kind_key): hint for hint in hints_of(db, owner_id)}
    return sum(_ask(db, owner_id, hints.get(found.key), found) for found in missing_letters(letters, today, ended))


def check_everyone(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Look for missing letters of every person. Returns counts only."""
    today = instance_now(now).date()
    owners = {row[0] for row in db.query(FileRecord.owner_id).filter(FileRecord.deleted_at.is_(None)).distinct()}
    owners |= {row[0] for row in db.query(RegularMailHint.owner_id).distinct()}
    new = failed = 0
    for owner_id in sorted(owners, key=lambda one: one or ""):
        try:
            found = check_owner(db, owner_id, today)
            db.commit()
        except Exception as exc:  # noqa: BLE001 - one person must not stop the others
            db.rollback()
            failed += 1
            logger.warning("Check for missing regular mail failed for one person: %s", type(exc).__name__)
            continue
        new += found
        db.expire_all()
    return {"owners": len(owners), "new": new, "failed": failed}


def answer(hint: RegularMailHint, said: str, today: dt.date) -> None:
    """Store what the owner said, one of :data:`ANSWERS`. Raises ``ValueError`` when it does not fit the hint."""
    if (said == "watch") != (hint.state == ENDED) and said != "undo":
        raise ValueError("The answer does not fit the state of the hint")
    if hint.state == ARRIVED or (said == "undo" and hint.state == OPEN):
        return  # nothing left to answer or to take back
    hint.state = ANSWERS[said]
    again = said == "later" and hint.asked < MAX_ASKED
    hint.ask_again_on = today + dt.timedelta(days=ASK_AGAIN_DAYS) if again else None


def hint_to_dict(hint: RegularMailHint) -> dict[str, Any]:
    """Return what a page shows about a hint."""
    return {
        "id": hint.id,
        "sender": hint.sender,
        "title": hint.title,
        "file_id": hint.file_id,
        "rhythm": hint.rhythm,
        "last_day": hint.last_day.isoformat(),
        "expected_on": hint.expected_on.isoformat(),
        "state": hint.state,
        "asked": hint.asked,
    }


def page_hints(db: Session, owner_id: str | None) -> dict[str, list[RegularMailHint]]:
    """Return the open questions of one person and the series that person has ended."""
    rows = (
        hints_of(db, owner_id)
        .outerjoin(FileRecord, FileRecord.id == RegularMailHint.file_id)
        .filter(
            RegularMailHint.state.in_((OPEN, ENDED)),
            # A letter in the trash is not joined, so its hint is hidden at once.
            or_(RegularMailHint.file_id.is_(None), and_(FileRecord.id.isnot(None), FileRecord.deleted_at.is_(None))),
        )
        .order_by(RegularMailHint.expected_on, RegularMailHint.id)
        .all()
    )
    return {
        "open": [row for row in rows if row.state == OPEN and row.file_id],
        "ended": [row for row in rows if row.state == ENDED],
    }


def unmailed_hints(db: Session) -> dict[str, list[RegularMailHint]]:
    """Return the open questions that no daily mail has named yet, by owner."""
    grouped: dict[str, list[RegularMailHint]] = defaultdict(list)
    rows = (
        db.query(RegularMailHint)
        .join(FileRecord, FileRecord.id == RegularMailHint.file_id)
        .filter(
            RegularMailHint.state == OPEN,
            RegularMailHint.mailed_on.is_(None),
            RegularMailHint.owner_id.isnot(None),
            RegularMailHint.owner_id == FileRecord.owner_id,
            FileRecord.deleted_at.is_(None),
        )
        .order_by(RegularMailHint.expected_on, RegularMailHint.id)
    )
    for hint in rows:
        grouped[str(hint.owner_id)].append(hint)
    return dict(grouped)


def hint_lines(db: Session, hints: Iterable[RegularMailHint], locale: str) -> list[str]:
    """Return one line per hint for the daily mail. Sensitive letters are not named."""
    lines = []
    for hint in hints:
        if is_sensitive(db.get(FileRecord, hint.file_id)):
            lines.append(translate("regular_mail.private", locale))
            continue
        when = rhythm_text(str(hint.rhythm), format_date(hint.last_day, locale), locale)
        lines.append(f"{hint.sender}: {hint.title}. {when}")
    return lines


def rhythm_text(rhythm: str, last: str, locale: str) -> str:
    """Say how often a letter comes and when the last one was dated."""
    if rhythm not in RHYTHMS:
        raise ValueError("Unknown rhythm")
    return translate(f"regular_mail.{rhythm}", locale, date=last)
