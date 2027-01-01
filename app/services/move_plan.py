"""The plan for a move into a flat of one's own (#2140), and who has to know the new address (#2141).

A plan is a day and nine steps. Each step is a date in :mod:`app.services.own_dates`, so it also stands under "What is
coming up" and in the calendar. The page shows the next three only.

Sources for the days, read on 2027-01-01:

* Registration within two weeks after moving in, with the landlord's confirmation: § 17 and § 19 BMG.
  https://www.gesetze-im-internet.de/bmg/__17.html
* Electricity: a supplier can be chosen for a future day only, no longer backwards (since June 2025).
  https://www.verbraucherzentrale-niedersachsen.de/wissen/energie/preise-tarife-anbieterwechsel/stromversorgerwechsel-innerhalb-von-24-stunden-120320
* Forwarding of post: to be ordered at least five working days ahead.
  https://www.deutschepost.de/de/n/nachsendeservice/haeufige-fragen.html
* Broadcasting fee: one per flat, whoever lives there.
  https://www.rundfunkbeitrag.de/buergerinnen-und-buerger/informationen
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.models import Contract, FileRecord, LetterAddress, LetterDraft, OwnDate
from app.services import guide_state, matters, own_dates, reply_drafts
from app.utils.contracts import provider_key
from app.utils.i18n import format_date
from app.utils.protection import metadata_of
from app.utils.start_page import own_files

PART = "move"
FORWARDING_URL = "https://www.deutschepost.de/de/n/nachsendeservice.html"
FEE_URL = "https://www.rundfunkbeitrag.de/"
#: A soft step whose day is over when the plan is made gets this many days from now on.
CATCH_UP_DAYS = 3
MAX_LETTERS = 2000
LETTER_MONTHS = 24
MAX_SENDERS = 60
#: Whom no letter may name yet.
FIXED = ("employer", "health", "bank")
DONE, SKIPPED = "done", "skip"


@dataclass(frozen=True)
class Step:
    """One thing to do. ``days`` counts from the day of the move; ``path`` is the page that helps, if there is one.

    ``firm`` marks a day that a law sets. It stays as it is even when it is over.
    """

    key: str
    days: int
    path: str | None = None
    firm: bool = False


STEPS = (
    Step("internet", -28, "/contracts/new?category=telecom"),
    Step("forwarding", -10, FORWARDING_URL),
    Step("power", -7, "/contracts/new?category=energy"),
    Step("papers", 0, "/upload"),
    Step("meters", 0, "/upload"),
    Step("insurance", 0, "/contracts/new?category=insurance"),
    Step("register", 14, None, firm=True),
    Step("address", 14, "/move/address"),
    Step("fee", 30, FEE_URL),
)
STEP_KEYS = tuple(step.key for step in STEPS)


def _ref(key: str) -> str:
    return f"{own_dates.MOVE}:{key}"


def moving_day(db: Session, owner_id: str) -> dt.date | None:
    """Return the day of the move, or ``None`` when there is no plan."""
    try:
        return dt.date.fromisoformat(str(guide_state.load(db, owner_id, PART).get("day") or ""))
    except ValueError:
        return None


def set_day(db: Session, owner_id: str, day: dt.date, today: dt.date | None = None) -> None:
    """Make the plan, or move its open steps to another day. Steps that are done stay done. The caller commits."""
    today = today or dt.date.today()
    guide_state.save(db, owner_id, PART, {**guide_state.load(db, owner_id, PART), "day": day.isoformat()})
    for step in STEPS:
        known = own_dates.find(db, owner_id, _ref(step.key))
        if known is not None and known.status != "open":
            continue
        due = day + dt.timedelta(days=step.days)
        if due < today and not step.firm:
            due = today + dt.timedelta(days=CATCH_UP_DAYS)
        own_dates.put(db, owner_id, own_dates.MOVE, _ref(step.key), due)


def contract_added(db: Session, owner_id: str, category: str | None) -> None:
    """Tick off the step that asked for a contract of this kind. The caller commits."""
    key = {"telecom": "internet", "energy": "power", "insurance": "insurance"}.get(category or "")
    row = own_dates.find(db, owner_id, _ref(key)) if key else None
    if row is not None and row.status == "open":
        own_dates.set_status(row, "done")


def forget(db: Session, owner_id: str) -> None:
    """Delete the plan with its steps. Who knows the new address is kept. The caller commits."""
    state = guide_state.load(db, owner_id, PART)
    state.pop("day", None)
    guide_state.save(db, owner_id, PART, state)
    db.query(OwnDate).filter_by(owner_id=owner_id, kind=own_dates.MOVE).delete(synchronize_session="fetch")


def steps_of(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """Return the steps of the plan with day and status, the next one first."""
    by_ref = {str(row.ref): row for row in db.query(OwnDate).filter_by(owner_id=owner_id, kind=own_dates.MOVE).all()}
    found = [
        {"key": step.key, "path": step.path, "firm": step.firm, "day": row.due_date, "status": row.status, "id": row.id}
        for step in STEPS
        if (row := by_ref.get(_ref(step.key))) is not None
    ]
    return sorted(found, key=lambda one: (one["day"], STEP_KEYS.index(one["key"])))


# ---------------------------------------------------------------------------
# The new address
# ---------------------------------------------------------------------------


def _marks(db: Session, owner_id: str) -> dict[str, str]:
    marks = guide_state.load(db, owner_id, PART).get("told")
    return marks if isinstance(marks, dict) else {}


def mark(db: Session, owner_id: str, key: str, status: str | None) -> None:
    """Note that somebody knows the new address (``done``) or need not know it (``skip``). The caller commits."""
    marks = {name: value for name, value in _marks(db, owner_id).items() if name != key}
    if status:
        marks[key] = status
    guide_state.save(db, owner_id, PART, {**guide_state.load(db, owner_id, PART), "told": marks})


def old_address(db: Session, owner_id: str) -> str:
    """Return the address before the move, as the person wrote it."""
    return str(guide_state.load(db, owner_id, PART).get("old") or "")


def keep_old_address(db: Session, owner_id: str, text: str) -> None:
    """Keep the address before the move. The caller commits."""
    guide_state.save(db, owner_id, PART, {**guide_state.load(db, owner_id, PART), "old": text.strip()})


def senders(db: Session, request: Request, owner_id: str | None, today: dt.date | None = None) -> list[dict[str, Any]]:
    """Return who writes to the person: running contracts first, then the senders of their own letters, newest first.

    Only the person's own letters of the last two years count, never those of others in the Tribe.
    """
    account = own_dates.account(owner_id)
    marks = _marks(db, account)
    found: dict[str, dict[str, Any]] = {}

    def add(name: str, number: str, contract: bool, day: dt.date | None) -> None:
        key = provider_key(name)[:200]
        if len(key) < 3:
            return
        known = found.setdefault(key, {"key": key, "name": name, "number": "", "contract": contract, "day": None})
        known["number"] = known["number"] or number
        known["day"] = max(filter(None, (known["day"], day)), default=None)

    owned = Contract.owner_id.is_(None) if owner_id is None else Contract.owner_id == owner_id
    for contract in db.query(Contract).filter(owned, Contract.status == "active").order_by(Contract.provider):
        add(str(contract.provider), str(contract.reference or ""), True, None)
    since = dt.datetime.combine((today or dt.date.today()) - dt.timedelta(days=LETTER_MONTHS * 30), dt.time())
    letters = own_files(db.query(FileRecord), request, owner_id).with_entities(
        FileRecord.ai_metadata, FileRecord.created_at
    )
    rows = (
        letters.filter(FileRecord.deleted_at.is_(None), FileRecord.is_duplicate.is_(False))
        .filter(FileRecord.ai_metadata.isnot(None), FileRecord.created_at >= since)
        .order_by(FileRecord.id.desc())
        .limit(MAX_LETTERS)
    )
    for row in rows:
        add(matters.counterparty_of(metadata_of(row)), "", False, row.created_at.date() if row.created_at else None)
    people = sorted(found.values(), key=lambda one: (not one["contract"], -(one["day"] or dt.date.min).toordinal()))
    fixed = [{"key": f"fixed:{key}", "fixed": key, "name": "", "number": "", "contract": False} for key in FIXED]
    return [{**one, "status": marks.get(one["key"])} for one in [*fixed, *people[:MAX_SENDERS]]]


def write(db: Session, owner_id: str, sender: dict[str, Any]) -> LetterDraft:
    """Return a letter that tells *sender* the new address, ready to be checked and sent. The caller commits.

    The letter is German, like the other templates in :mod:`app.services.reply_letter`.
    """
    draft = reply_drafts.create_letter(db, owner_id)
    content = reply_drafts.content_of(draft)
    new = content["sender"]
    day = moving_day(db, owner_id)
    when = f" seit dem {format_date(day, 'de')}" if day and day <= dt.date.today() else ""
    if day and day > dt.date.today():
        when = f" ab dem {format_date(day, 'de')}"
    lines = [
        content["body"].strip(),
        f"meine Anschrift ändert sich. Bitte verwenden Sie{when} nur noch die neue.",
    ]
    if old := old_address(db, owner_id):
        lines.append(f"Bisherige Anschrift:\n{old}")
    place = " ".join(part for part in (new.get("zip"), new.get("city")) if part)
    lines.append("Neue Anschrift:\n" + "\n".join(part for part in (new.get("name"), new.get("street"), place) if part))
    lines.append("Bitte bestätigen Sie mir die Änderung kurz.")
    known = db.query(LetterAddress).filter_by(owner_id=owner_id, party_key=sender["key"], hidden=False).one_or_none()
    recipient = {"name": sender["name"][:80]}
    if known is not None:
        recipient = {
            key: str(getattr(known, key) or "") for key in ("name", "extra", "street", "zip", "city", "country")
        }
    subject = "Meine neue Anschrift" + (f", {sender['number']}" if sender["number"] else "")
    reply_drafts.change(
        db, draft, {"recipient": recipient, "subject": subject, "body": "\n\n".join(lines)}, remember=False
    )
    return draft
