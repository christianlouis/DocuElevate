"""Cancellations from the letter to its confirmation (#2067).

Each one is a filed draft of the kind ``cancellation``. Its state comes from what is known: whether it was sent, what the
post says, how long the person waits, and whether they said that it is confirmed. A letter that came in afterwards is
only suggested as the confirmation; the person decides. Whether a cancellation is valid is never judged here. No AI.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session, defer

from app.config import settings
from app.models import Contract, ContractDocument, FileRecord, LetterDraft, MatterDocument, SentLetter
from app.services import contract_dates, matters, reply_drafts
from app.services.letters import DELIVERED, RETURNED, arrival, tracking_url
from app.services.reply_letter import CANCELLATION, GREETING, day_text
from app.utils.fact_reminders import REMINDER_HOUR, instance_now, language_of_owner, notify_owner
from app.utils.i18n import translate

logger = logging.getLogger(__name__)

#: How long the person waits for a confirmation at first.
WAIT_DAYS = 14
MAX_ANSWERS = 3
WRITTEN, SENT, MISSING, CONFIRMED = "written", "sent", "missing", "confirmed"
#: What needs the person comes first.
STATES = (RETURNED, MISSING, WRITTEN, SENT, DELIVERED, CONFIRMED)
_ON_ITS_WAY = ("sending", "unclear", "accepted", "held", "sent")


@dataclass
class Cancellation:
    """One cancellation as the overview shows it."""

    draft: LetterDraft
    record: FileRecord
    to: str
    state: str
    written_on: dt.date
    sent_on: dt.date | None = None
    confirm_by: dt.date | None = None
    cancel_by: dt.date | None = None
    tracking: str | None = None
    tracking_url: str | None = None
    answers: list[FileRecord] = field(default_factory=list)


def _sent(db: Session, draft: LetterDraft) -> SentLetter | None:
    """Return the newest real letter that went out with this cancellation."""
    return (
        db.query(SentLetter)
        .filter(SentLetter.owner_id == draft.owner_id, SentLetter.file_id == draft.filed_file_id)
        .filter(SentLetter.is_test.is_(False), SentLetter.status.in_(_ON_ITS_WAY))
        .order_by(SentLetter.id.desc())
        .first()
    )


def _limit(draft: LetterDraft, letter: SentLetter | None) -> dt.date | None:
    """Return the day by which the confirmation should be there. Without one the letter has not gone out yet."""
    if draft.confirm_by is not None:
        return draft.confirm_by  # type: ignore[return-value]
    if letter is None or letter.confirmed_at is None:
        return None
    return letter.confirmed_at.date() + dt.timedelta(days=WAIT_DAYS)


def state_of(draft: LetterDraft, letter: SentLetter | None, today: dt.date) -> str:
    """Return one of :data:`STATES`."""
    if draft.confirmed_at is not None:
        return CONFIRMED
    arrived = arrival(letter) if letter is not None else None
    limit = _limit(draft, letter)
    if arrived == RETURNED and draft.confirm_by is None:
        return RETURNED
    if limit is None:
        return WRITTEN
    if limit < today:
        return MISSING
    return DELIVERED if arrived == DELIVERED else SENT


def _refused(draft: LetterDraft) -> list[int]:
    return list(reply_drafts.content_of(draft).get("no_confirmation") or [])


def answers_of(db: Session, draft: LetterDraft, record: FileRecord) -> list[FileRecord]:
    """Return letters that came in since, in the same matter or for the same contract, the newest first."""
    matter = matters.linked_matter(db, int(record.id))
    places = []
    if matter is not None:
        linked = db.query(MatterDocument.file_id).filter(
            MatterDocument.matter_id == matter.id,
            MatterDocument.status == matters.LINKED,
            MatterDocument.direction == "in",
        )
        places.append(FileRecord.id.in_(linked))
    if draft.contract_id is not None:
        papers = db.query(ContractDocument.file_id).filter(ContractDocument.contract_id == draft.contract_id)
        places.append(FileRecord.id.in_(papers))
    if not places:
        return []
    written = draft.filed_at.date()
    own = db.query(LetterDraft.filed_file_id).filter(LetterDraft.filed_file_id.isnot(None))
    rows = (
        db.query(FileRecord)
        .options(defer(FileRecord.ocr_text))
        .filter(or_(*places), FileRecord.deleted_at.is_(None), FileRecord.is_duplicate.is_(False))
        .filter(matters.is_same(FileRecord.owner_id, record.owner_id), FileRecord.id.notin_(own))
        .filter(FileRecord.id.notin_(_refused(draft)))
        .order_by(FileRecord.id.desc())
        .limit(MAX_ANSWERS * 10)
    )
    return [one for one in rows if (day := matters.letter_day(one)) is not None and day >= written][:MAX_ANSWERS]


def _filed(db: Session, owner_id: str | None = None):  # type: ignore[no-untyped-def]
    query = (
        db.query(LetterDraft, FileRecord)
        .join(FileRecord, FileRecord.id == LetterDraft.filed_file_id)
        .filter(LetterDraft.kind == CANCELLATION, LetterDraft.filed_at.isnot(None), FileRecord.deleted_at.is_(None))
    )
    return query if owner_id is None else query.filter(LetterDraft.owner_id == owner_id)


def find(db: Session, owner_id: str, draft_id: int) -> tuple[LetterDraft, FileRecord] | None:
    """Return a filed cancellation of this person."""
    row = _filed(db, owner_id).filter(LetterDraft.id == draft_id).first()
    return (row[0], row[1]) if row is not None else None


def view(db: Session, draft: LetterDraft, record: FileRecord, today: dt.date | None = None) -> Cancellation:
    """Return what is known about one cancellation."""
    letter = _sent(db, draft)
    contract = db.get(Contract, draft.contract_id) if draft.contract_id else None
    state = state_of(draft, letter, today or dt.date.today())
    return Cancellation(
        draft=draft,
        record=record,
        to=str(reply_drafts.content_of(draft)["recipient"]["name"]),
        state=state,
        written_on=draft.filed_at.date(),
        sent_on=letter.confirmed_at.date() if letter is not None and letter.confirmed_at else None,
        confirm_by=_limit(draft, letter),
        cancel_by=contract.cancel_by if contract is not None else None,  # type: ignore[arg-type]
        tracking=str(letter.tracking_status) if letter is not None and letter.tracking_status else None,
        tracking_url=tracking_url(letter) if letter is not None else None,
        answers=[] if state == CONFIRMED else answers_of(db, draft, record),
    )


def overview(db: Session, owner_id: str, today: dt.date | None = None) -> list[Cancellation]:
    """Return the cancellations of a person: first what needs them, then the newest."""
    rows = _filed(db, owner_id).order_by(LetterDraft.filed_at.desc(), LetterDraft.id.desc()).limit(200)
    found = [view(db, draft, record, today) for draft, record in rows]
    return sorted(found, key=lambda one: STATES.index(one.state) if not one.answers else -1)


def wait(db: Session, draft: LetterDraft, until: dt.date) -> None:
    """Wait for the confirmation until a day. This also says that the letter went out. The caller commits."""
    draft.confirm_by = until
    draft.confirm_reminded = None


def confirm(db: Session, draft: LetterDraft, record: FileRecord, answer: FileRecord | None) -> None:
    """The person says that it is confirmed: contract and matter are done. The caller commits."""
    draft.confirmed_at = dt.datetime.now(dt.timezone.utc)
    draft.confirmed_file_id = answer.id if answer is not None else None
    contract = db.get(Contract, draft.contract_id) if draft.contract_id else None
    if contract is not None and contract.status in ("active", "suggested"):
        contract.status = "ended"
        contract_dates.sync(db, contract)
    if answer is not None and matters.takes_part(db, answer) and matters.linked_matter(db, int(answer.id)) is None:
        matters.bring_together(db, answer, record)
    matter = matters.linked_matter(db, int(record.id))
    if matter is not None:
        matters.set_state(matter, matters.DONE, source=matters.BY_USER, reason=matters.BY_USER)


def reopen(db: Session, draft: LetterDraft, record: FileRecord) -> None:
    """Take a confirmation back, with what it closed. The caller commits."""
    if draft.confirmed_at is None:
        return
    draft.confirmed_at = None
    draft.confirmed_file_id = None
    contract = db.get(Contract, draft.contract_id) if draft.contract_id else None
    if contract is not None and contract.status == "ended":
        contract.status = "active"
        contract_dates.sync(db, contract)
    matter = matters.linked_matter(db, int(record.id))
    if matter is not None and matter.state == matters.DONE:
        matters.set_state(matter, matters.OPEN, source=matters.BY_USER)


def refuse(db: Session, draft: LetterDraft, file_id: int) -> None:
    """A letter is not the confirmation and is not suggested again. The caller commits."""
    content = reply_drafts.content_of(draft)
    content["no_confirmation"] = sorted({*_refused(draft), file_id})
    draft.content = json.dumps(content, ensure_ascii=False)
    db.flush()


def ask_again(db: Session, draft: LetterDraft) -> LetterDraft:
    """Return a new letter that asks for the confirmation. Nothing is sent. The caller commits."""
    owner_id, content = str(draft.owner_id), reply_drafts.content_of(draft)
    letter = reply_drafts.create_letter(db, owner_id)
    day = day_text(draft.filed_at.date().isoformat())
    paragraphs = (
        GREETING,
        f"am {day} habe ich Ihnen die Kündigung geschickt, um die es hier geht. Eine Bestätigung habe ich noch nicht "
        "erhalten.",
        "Bitte bestätigen Sie mir die Kündigung und das Datum, zu dem der Vertrag endet, schriftlich.",
    )
    new: dict[str, Any] = {
        **reply_drafts.content_of(letter),
        # In the same name as the cancellation, also when that is somebody else's.
        **{key: content[key] for key in ("sender", "sender_id", "behalf", "under_name") if key in content},
        "recipient": content["recipient"],
        "number": content.get("number") or "",
        "number_label": content.get("number_label") or "Ihr Zeichen",
        "no_number": not content.get("number"),
        "subject": f"Bestätigung meiner Kündigung vom {day}",
        "body": "\n\n".join(paragraphs),
        "edited": True,
    }
    letter.content = json.dumps(new, ensure_ascii=False)
    db.flush()
    return letter


def send_reminders(db: Session, now: dt.datetime | None = None) -> int:
    """Tell each person once that a confirmation did not come in time. Safe to repeat. Returns how many were named."""
    local = instance_now(now)
    if local.hour < REMINDER_HOUR:
        return 0
    told = 0
    base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    for draft, _record in _filed(db).filter(LetterDraft.confirmed_at.is_(None)).order_by(LetterDraft.id).all():
        try:
            letter = _sent(db, draft)
            limit = _limit(draft, letter)
            if limit is None or draft.confirm_reminded == limit or state_of(draft, letter, local.date()) != MISSING:
                continue
            owner_id = str(draft.owner_id)
            locale = language_of_owner(db, owner_id)
            name = str(reply_drafts.content_of(draft)["recipient"]["name"])
            notify_owner(
                db,
                owner_id,
                title=translate("cancellations.remind_title", locale),
                detail=translate("cancellations.remind_text", locale, name=name) + f"\n{base}/cancellations",
                push_key="cancellations.remind_push",
                count=1,
            )
        except Exception as exc:  # noqa: BLE001 - one person must not stop the others
            logger.warning("Reminder about a cancellation failed (%s)", type(exc).__name__)
            continue
        draft.confirm_reminded = limit
        db.commit()
        told += 1
    return told
