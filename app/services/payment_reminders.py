"""Is a payment reminder justified (#1940)? Its invoices, whether they were paid, and what was added.

The invoices are the earlier letters of the same matter with a payment, those that share a number with the reminder
when there are any. Nothing here is stored: every answer follows from the letters, their payments and the owner's bank
statements, so a letter that moves or a payment that is undone needs no repair. It says nothing about the law.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import func
from sqlalchemy.orm import Session, defer

from app.models import BankLine, DocumentFact, DocumentReference, FileRecord, Matter, MatterDocument, PaymentLink
from app.services.matters import BY_RULE, DONE, LINKED, OPEN, REF_REFUSED, letter_day, set_state
from app.services.payment_matching import REJECTED
from app.utils.attention_items import document_name
from app.utils.i18n import format_date, translate
from app.utils.money import shown_money
from app.utils.protection import metadata_of

PAYMENT = "payment_due"
#: The states of an invoice. ``check``: a payment may belong to it, or one of another amount does.
PAID = "paid"
UNPAID = "unpaid"
CHECK = "check"
UNKNOWN = "unknown"

_REMINDER = re.compile(
    r"(?<!ab)mahn(?:ung|bescheid|schreiben)|zahlungserinnerung|inkasso|vollstreckungsbescheid"
    r"|payment[ _-]reminder|overdue|dunning|(?:debt|collection)[ _-](?:collection|notice|letter)",
    re.IGNORECASE,
)
_INVOICE = re.compile(r"rechnung|invoice|\bbill\b", re.IGNORECASE)


@dataclass
class Demand:
    """A letter that asks for money, with its payments that nobody dismissed."""

    id: int
    title: str
    day: dt.date | None
    keys: frozenset[str]
    is_reminder: bool
    facts: list[DocumentFact]

    @property
    def cents(self) -> int | None:
        """The amount, unless the letter names none or several, such as instalments."""
        if len(self.facts) != 1 or not self.facts[0].amount_cents:
            return None
        return int(self.facts[0].amount_cents)

    @property
    def currency(self) -> str:
        return str((self.facts[0].currency if self.facts else None) or "EUR")

    @property
    def is_open(self) -> bool:
        return any(fact.status == "open" for fact in self.facts)

    @property
    def paid_on(self) -> dt.date | None:
        """The day of the last payment, or the day a person said that it is done."""
        if not self.facts or self.is_open:
            return None
        days = [fact.paid_on or (fact.resolved_at.date() if fact.resolved_at else None) for fact in self.facts]
        return max((day for day in days if day), default=None)


@dataclass
class Invoice:
    """An invoice as the reminder's reader needs it. ``day`` is when it was paid, by the bank or by the person's word."""

    letter: Demand
    state: str = UNKNOWN
    day: dt.date | None = None
    by_bank: bool = False
    #: The first entry in the bank statements when it is later than the invoice, so that a payment may be missing.
    gap_until: dt.date | None = None


@dataclass
class Claim:
    """A payment reminder with the invoices it is about."""

    letter: Demand
    invoices: list[Invoice]
    #: How much more it asks for than the invoices, and never a guess: None when an amount is not known.
    extra_cents: int | None = None
    #: The newest booking DocuElevate knows of the owner.
    statement_day: dt.date | None = None
    earlier: list[Demand] = field(default_factory=list)


def is_payment_reminder(kind: str | None, title: str | None = None) -> bool:
    """Whether a letter is a reminder, a default summons or from a collector: by its type, or by how its title starts."""
    return bool(_REMINDER.search(kind or "") or _REMINDER.match((title or "").strip()))


def _demands(db: Session, matter_ids: Iterable[int]) -> dict[int, list[Demand]]:
    """Return the incoming letters of each matter that are about a payment, the oldest first."""
    rows = (
        db.query(MatterDocument.matter_id, FileRecord)
        .join(FileRecord, FileRecord.id == MatterDocument.file_id)
        .options(defer(FileRecord.ocr_text))
        .filter(
            MatterDocument.matter_id.in_(list(matter_ids)),
            MatterDocument.status == LINKED,
            MatterDocument.direction == "in",
            FileRecord.deleted_at.is_(None),
        )
        .all()
    )
    ids = [int(record.id) for _, record in rows]
    facts: dict[int, list[DocumentFact]] = defaultdict(list)
    for fact in db.query(DocumentFact).filter(
        DocumentFact.file_id.in_(ids), DocumentFact.kind == PAYMENT, DocumentFact.status != "dismissed"
    ):
        facts[int(fact.file_id)].append(fact)
    keys: dict[int, set[str]] = defaultdict(set)
    for file_id, key in db.query(DocumentReference.file_id, DocumentReference.value_key).filter(
        DocumentReference.file_id.in_(ids), func.coalesce(DocumentReference.state, "") != REF_REFUSED
    ):
        keys[int(file_id)].add(str(key))
    found: dict[int, list[Demand]] = defaultdict(list)
    for matter_id, record in rows:
        file_id, metadata = int(record.id), metadata_of(record)
        kind, title = str(metadata.get("document_type") or ""), document_name(record)
        reminder = is_payment_reminder(kind, title)
        if reminder or facts[file_id] or _INVOICE.search(kind):
            found[int(matter_id)].append(
                Demand(file_id, title, letter_day(record, metadata), frozenset(keys[file_id]), reminder, facts[file_id])
            )
    for letters in found.values():
        letters.sort(key=lambda one: (one.day or dt.date.min, one.is_reminder, one.id))
    return found


def _extra(letter: Demand, invoices: list[Demand]) -> int | None:
    """Return the difference to all invoices, or to the unpaid ones when the reminder left the paid ones out."""
    if letter.cents is None or not invoices:
        return None
    for some in (invoices, [one for one in invoices if one.is_open]):
        amounts = [one.cents for one in some if one.currency == letter.currency]
        known = [cents for cents in amounts if cents is not None]
        if some and len(known) == len(some) and letter.cents >= sum(known):
            return letter.cents - sum(known)
    return None


def _claims(letters: list[Demand]) -> list[Claim]:
    claims = []
    for position, letter in enumerate(letters):
        if not letter.is_reminder:
            continue
        before = letters[:position]
        near = [one for one in before if one.keys & letter.keys] or before
        invoices = [one for one in near if not one.is_reminder]
        claims.append(
            Claim(
                letter,
                [Invoice(one) for one in invoices],
                extra_cents=_extra(letter, invoices),
                earlier=[one for one in near if one.is_reminder],
            )
        )
    return claims


def claims_of(db: Session, matter_id: int, owner_id: str | None) -> list[Claim]:
    """Return the reminders of a matter with the state of every invoice. Only for the owner: it names payments."""
    claims = _claims(_demands(db, [matter_id]).get(matter_id, []))
    if not claims:
        return []
    owner = owner_id or ""
    oldest, newest = (
        db.query(func.min(BankLine.booking_date), func.max(BankLine.booking_date))
        .filter(BankLine.owner_id == owner)
        .one()
    )
    ids = {one.letter.id for claim in claims for one in [*claim.invoices, claim]}
    payments: dict[int, list[tuple[PaymentLink, BankLine]]] = defaultdict(list)
    for link, line in (
        db.query(PaymentLink, BankLine)
        .join(BankLine, BankLine.id == PaymentLink.line_id)
        .filter(
            PaymentLink.owner_id == owner,
            PaymentLink.file_id.in_(ids),
            PaymentLink.status != REJECTED,
            BankLine.amount_cents < 0,
        )
        .order_by(BankLine.booking_date)
    ):
        payments[int(link.file_id)].append((link, line))
    for claim in claims:
        claim.statement_day = newest
        for invoice in claim.invoices:
            _judge(invoice, payments[invoice.letter.id], oldest, newest)
    return claims


def _judge(
    invoice: Invoice,
    payments: list[tuple[PaymentLink, BankLine]],
    oldest: dt.date | None,
    newest: dt.date | None,
) -> None:
    letter = invoice.letter
    if letter.facts and not letter.is_open:
        invoice.state, invoice.day = PAID, letter.paid_on
        invoice.by_bank = all(fact.paid_on for fact in letter.facts)
        return
    for link, line in payments:
        # A link from before payments closed invoices (#1939), or an invoice that never named a payment.
        same = letter.cents == -int(line.amount_cents) and letter.currency == str(line.currency)
        if link.status == LINKED and (same or not letter.facts):
            invoice.state, invoice.day, invoice.by_bank = PAID, line.booking_date, True
            return
    if payments:
        invoice.state = CHECK
    elif oldest is not None and newest is not None and letter.day is not None and newest > letter.day:
        if oldest <= letter.day:
            invoice.state = UNPAID
        else:  # it may have been paid before the first entry
            invoice.gap_until = oldest


def _replaced(claim: Claim) -> set[int]:
    """Return the open payments that *claim* asks for again, and its own when the invoices were paid before it."""
    letter, invoices = claim.letter, [one.letter for one in claim.invoices]
    found: set[int] = set()
    if letter.cents is not None:
        unpaid = [one for one in invoices if one.is_open]
        same = [one for one in unpaid if one.cents is not None and one.currency == letter.currency]
        if len(same) == len(unpaid) and sum(one.cents or 0 for one in same) <= letter.cents:
            again = [
                one
                for one in claim.earlier
                if one.is_open and one.cents and one.currency == letter.currency and one.cents <= letter.cents
            ]
            dated = [one for one in same if one.facts[0].due_date]
            if letter.is_open and letter.facts[0].due_date is None and dated and len(dated) == len(same):
                found.add(int(letter.facts[0].id))  # the invoice says since when it is due
            else:
                found |= {int(one.facts[0].id) for one in [*same, *again]}
    paid = [one.paid_on for one in invoices if one.facts and not one.is_open]
    if invoices and len(paid) == len(invoices):
        in_time = all(day is not None and letter.day is not None and day <= letter.day for day in paid)
        if in_time or not claim.extra_cents:
            found |= {int(fact.id) for fact in letter.facts if fact.status == "open"}
    return found


def replaced_payments(
    db: Session, *, owner_id: str | None = None, matter_ids: Iterable[int] | None = None
) -> frozenset[int]:
    """Return the ids of open payments that are in no list of coming payments, because another entry stands for them.

    A reminder asks for the invoice again: only the reminder counts, with its amount and its date, or only the invoice
    when the reminder names no date. When the invoice was
    paid before the reminder was written, the reminder does not count either; one that asks for more and came before
    the payment does. The payments themselves stay open, so that a bank statement can still close them.

    Args:
        db: Database session.
        owner_id: Only payments of this person; None looks at everybody's.
        matter_ids: Only these matters.
    """
    if matter_ids is None:
        query = (
            db.query(MatterDocument.matter_id)
            .join(DocumentFact, DocumentFact.file_id == MatterDocument.file_id)
            .filter(MatterDocument.status == LINKED, DocumentFact.kind == PAYMENT, DocumentFact.status == "open")
        )
        if owner_id is not None:
            query = query.filter(DocumentFact.owner_id == owner_id)
        matter_ids = [int(row[0]) for row in query.distinct()]
    found: set[int] = set()
    for letters in _demands(db, matter_ids).values() if matter_ids else ():
        for claim in _claims(letters):
            found |= _replaced(claim)
    return frozenset(found)


def describe(invoice: Invoice, statement_day: dt.date | None, locale: str | None) -> str:
    """Return what DocuElevate knows about the payment of an invoice, as one sentence for its owner."""
    if invoice.state == PAID and invoice.day is not None:
        key = "upcoming.paid_on" if invoice.by_bank else "matters.invoice_marked_on"
        return translate(key, locale, date=format_date(invoice.day, locale or "en"))
    if invoice.state == UNKNOWN and invoice.gap_until is not None:
        return translate("matters.invoice_unknown_before", locale, date=format_date(invoice.gap_until, locale or "en"))
    if invoice.state == UNKNOWN and statement_day is not None:
        return translate("matters.invoice_unknown_since", locale, date=format_date(statement_day, locale or "en"))
    day = format_date(statement_day, locale or "en") if statement_day else ""
    return translate(f"matters.invoice_{invoice.state}", locale, date=day)


def describe_extra(claim: Claim, locale: str | None) -> str:
    """Return how much more the reminder asks for, or nothing."""
    if not claim.extra_cents:
        return ""
    return translate(
        "matters.reminder_extra", locale, amount=shown_money(claim.extra_cents, claim.letter.currency, locale or "en")
    )


def _matters_with(db: Session, file_ids: Iterable[int], *states: object) -> list[Matter]:
    linked = db.query(MatterDocument.matter_id).filter(
        MatterDocument.file_id.in_(set(file_ids)), MatterDocument.status == LINKED
    )
    return db.query(Matter).filter(Matter.id.in_(linked), *states).all()


def close_paid(db: Session, file_ids: Iterable[int]) -> int:
    """Set the matters of documents that a bank statement just paid to done, unless something in them is still open."""
    closed = 0
    for matter in _matters_with(db, file_ids, Matter.state == OPEN):
        still_open = {
            int(row[0])
            for row in db.query(DocumentFact.id)
            .join(MatterDocument, MatterDocument.file_id == DocumentFact.file_id)
            .join(FileRecord, FileRecord.id == DocumentFact.file_id)
            .filter(
                MatterDocument.matter_id == matter.id, MatterDocument.status == LINKED, DocumentFact.status == "open"
            )
        }
        if not still_open - replaced_payments(db, matter_ids=[int(matter.id)]):
            set_state(matter, DONE, source=BY_RULE, reason="paid")
            closed += 1
    return closed


def reopen_unpaid(db: Session, file_ids: Iterable[int]) -> None:
    """Open the matters again that a payment closed, because it does not belong to these documents after all."""
    for matter in _matters_with(db, file_ids, Matter.state == DONE, Matter.done_reason == "paid"):
        set_state(matter, OPEN, source=BY_RULE)
