"""Remind the owner to change a standing order or transfer because a letter names a new amount.

Two things must be known, otherwise nothing is said:

* **The amount changes.** A letter names a new price and its first day (``price_change``), or it asks for the same
  amount on several days, such as a property tax notice, and the last payment to this payee was another amount.
* **The person changes it on their own.** They said on the contract how they pay, or the bank named the last payment to
  this payee a standing order or a transfer. A direct debit follows by itself.

One reminder per letter, two weeks before the first day, because a bank may need a few days to change an order. When the
letter arrives later than that, the reminder goes out with the next run. No AI, and only the owner hears about it: the
message says something about their bank account.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import cast

from sqlalchemy.orm import Session, defer

from app.config import settings
from app.models import (
    BankLine,
    Contract,
    ContractDocument,
    ContractPrice,
    DocumentFact,
    FileRecord,
    FinancialAccount,
)
from app.services.payment_matching import is_transfer, own_number_hashes, reference_numbers
from app.utils.attention_items import is_sensitive
from app.utils.contracts import OPEN_STATUSES
from app.utils.document_facts import valid_iban
from app.utils.encryption import decrypt_value
from app.utils.fact_reminders import (
    MAX_LISTED,
    MIN_CONFIDENCE_FOR_LEAD,
    REMINDER_HOUR,
    instance_now,
    language_of_owner,
    notify_owner,
)
from app.utils.i18n import format_date, translate
from app.utils.learned_identifiers import digest
from app.utils.money import shown_money
from app.utils.payment_kind import PAID_BY_HAND, STANDING_ORDER
from app.utils.payment_rules import Receipt, words
from app.utils.protection import metadata_of

logger = logging.getLogger(__name__)

#: How long before the first day of the new amount the reminder goes out.
LEAD_DAYS = 14
#: A letter that arrives after that day is still worth a reminder for this long.
LATE_DAYS = 31
#: How far back a payment says how somebody is paid; long enough for one payment a year.
HISTORY_DAYS = 400
#: Two amounts to one payee within this time are two agreements, and nobody knows which one the letter means.
SAME_ROUND_DAYS = 20
#: A larger step is rather another period, such as a price per year instead of per month.
MAX_FACTOR = 3


@dataclass(frozen=True)
class PaymentChange:
    """A payment whose amount the owner has to change."""

    fact: DocumentFact
    record: FileRecord
    name: str
    new_cents: int
    #: None when only the letter says that the amount changes.
    old_cents: int | None
    kind: str

    @property
    def day(self) -> dt.date:
        """The first day of the new amount."""
        return cast(dt.date, self.fact.due_date)


def _same_party(one: str | None, other: str | None) -> bool:
    """Whether two names mean the same payee: all telling words of the shorter one are in the other, at least two."""
    a, b = words(one), words(other)
    small, large = sorted((a, b), key=len)
    return bool(small) and (a == b or (len(small) >= 2 and small <= large))


def _similar_size(old: int, new: int) -> bool:
    return new <= old * MAX_FACTOR and old <= new * MAX_FACTOR


class _Payments:
    """The money that left the accounts of one owner."""

    def __init__(self, db: Session, owner: str, today: dt.date) -> None:
        own = own_number_hashes(db, owner)
        rows = (
            db.query(BankLine)
            .join(FinancialAccount, FinancialAccount.id == BankLine.account_id)
            .filter(
                BankLine.owner_id == owner,
                FinancialAccount.owner_id == owner,
                FinancialAccount.status != "ignored",
                BankLine.amount_cents < 0,
                BankLine.booking_date >= today - dt.timedelta(days=HISTORY_DAYS),
            )
            .order_by(BankLine.booking_date, BankLine.id)
        )
        self.lines = [line for line in rows if not is_transfer(line, own)]

    def to(self, keys: set[str], names: list[str], numbers: list[str], currency: str) -> list[BankLine]:
        """Return the payments to one payee, oldest first: by IBAN, else by name; by number if the letter has one."""
        lines = [line for line in self.lines if line.currency == currency]
        found = [line for line in lines if line.counterparty_key in keys] or [
            line for line in lines if any(_same_party(name, cast("str | None", line.counterparty)) for name in names)
        ]
        patterns = Receipt(id=0, amounts=frozenset(), numbers=tuple(numbers)).patterns
        numbered = [line for line in found if any(pattern.search(str(line.reference or "")) for pattern in patterns)]
        return numbered or found


def _last_payment(lines: list[BankLine]) -> BankLine | None:
    """Return the newest payment, unless the payee gets several different amounts at about the same time."""
    if not lines:
        return None
    if lines[-1].payment_kind in PAID_BY_HAND:
        # A single extra transfer says nothing about the standing order to the same payee.
        lines = [line for line in lines if line.payment_kind == STANDING_ORDER] or lines
    last = lines[-1]
    since = last.booking_date - dt.timedelta(days=SAME_ROUND_DAYS)
    if any(line.booking_date >= since and line.amount_cents != last.amount_cents for line in lines):
        return None
    return last


def _contract_of(db: Session, record: FileRecord) -> Contract | None:
    return (
        db.query(Contract)
        .join(ContractDocument, ContractDocument.contract_id == Contract.id)
        .filter(
            ContractDocument.file_id == record.id,
            Contract.owner_id == record.owner_id,
            Contract.status.in_(OPEN_STATUSES),
        )
        .order_by(Contract.id)
        .first()
    )


def _old_price(db: Session, contract: Contract, new: int, currency: str) -> int | None:
    """Return what the contract cost before *new*."""
    if contract.price_cents is not None and contract.price_cents != new:
        return int(contract.price_cents) if (contract.currency or "EUR") == currency else None
    earlier = (
        db.query(ContractPrice)
        .filter(ContractPrice.contract_id == contract.id, ContractPrice.price_cents != new)
        .order_by(ContractPrice.valid_until.desc(), ContractPrice.id.desc())
        .first()
    )
    if earlier is None or (earlier.currency or "EUR") != currency:
        return None
    return int(earlier.price_cents)


def _iban_keys(facts: list[DocumentFact]) -> set[str]:
    found = (valid_iban(decrypt_value(str(fact.iban))) for fact in facts if fact.iban)
    return {digest("account", iban) for iban in found if iban}


def _change(
    db: Session, fact: DocumentFact, record: FileRecord, facts: list[DocumentFact], payments: _Payments
) -> PaymentChange | None:
    """Return the change that *fact* stands for, or None when one of the two things is not known."""
    new, currency = int(fact.amount_cents or 0), str(fact.currency or "EUR")
    metadata = metadata_of(record)
    names = [str(name) for name in (fact.payee, metadata.get("correspondent"), metadata.get("absender")) if name]
    names = [name for name in names if name.strip().lower() != "unknown"]
    numbers = [*reference_numbers(metadata.get("reference_number")), str(fact.payment_reference or "")]
    contract = _contract_of(db, record)
    said = cast("str | None", contract.payment_kind) if contract else None
    lines = payments.to(_iban_keys(facts), names, numbers, currency)
    last = _last_payment(lines)
    kind = said or (cast("str | None", last.payment_kind) if last else None)
    if kind not in PAID_BY_HAND:
        return None
    old = -int(last.amount_cents) if last else None
    if old == new:
        return None  # changed already
    if old is None and contract is not None and not lines:
        old = _old_price(db, contract, new, currency)
    if old is not None and not _similar_size(old, new):
        old = None
    if old is None and fact.kind != "price_change":
        return None  # a bill, not a change
    return PaymentChange(fact, record, names[0] if names else str(fact.label), new, old, kind)


def _first_days(facts: list[DocumentFact], today: dt.date) -> list[DocumentFact]:
    """Return the facts of one letter that begin a new amount, one per amount.

    A single payment is a bill. The same amount on several days is a recurring one; the next of these days counts.
    """
    known = [
        fact
        for fact in facts
        if fact.status == "open"
        and fact.due_date
        and (fact.amount_cents or 0) > 0
        and (fact.confidence is None or fact.confidence >= MIN_CONFIDENCE_FOR_LEAD)
    ]
    found = [fact for fact in known if fact.kind == "price_change"]
    if not found:
        series: dict[tuple[int, str], list[DocumentFact]] = defaultdict(list)
        for fact in known:
            if fact.kind == "payment_due":
                series[int(fact.amount_cents), str(fact.currency)].append(fact)
        for group in series.values():
            ahead = [fact for fact in group if fact.due_date >= today]
            if len({fact.due_date for fact in group}) > 1 and ahead:
                found.append(min(ahead, key=lambda fact: (fact.due_date, fact.id)))
    first, last = today - dt.timedelta(days=LATE_DAYS), today + dt.timedelta(days=LEAD_DAYS)
    return [fact for fact in found if first <= fact.due_date <= last]


def payment_changes(db: Session, today: dt.date, *, again: bool = False) -> dict[str, list[PaymentChange]]:
    """Return the payments whose amount has to be changed, by owner; nothing is sent or marked.

    With *again* those that the owner was told about today are included: the daily mail lists them as well.
    """
    first, last = today - dt.timedelta(days=LATE_DAYS), today + dt.timedelta(days=LEAD_DAYS)
    wanted = db.query(DocumentFact.file_id).filter(
        DocumentFact.kind.in_(("price_change", "payment_due")),
        DocumentFact.status == "open",
        DocumentFact.amount_cents > 0,
        DocumentFact.due_date.between(first, last),
        DocumentFact.owner_id.isnot(None),
    )
    rows = (
        db.query(DocumentFact, FileRecord)
        .join(FileRecord, FileRecord.id == DocumentFact.file_id)
        .options(defer(FileRecord.ocr_text))
        .filter(
            DocumentFact.file_id.in_(wanted),
            DocumentFact.owner_id == FileRecord.owner_id,
            FileRecord.deleted_at.is_(None),
        )
        .order_by(DocumentFact.due_date, DocumentFact.id)
    )
    records: dict[int, FileRecord] = {}
    facts: dict[int, list[DocumentFact]] = defaultdict(list)
    for fact, record in rows:
        records[int(record.id)] = record
        facts[int(record.id)].append(fact)
    payments: dict[str, _Payments] = {}
    grouped: dict[str, list[PaymentChange]] = defaultdict(list)
    for file_id, group in facts.items():
        told = {_told_on(fact) for fact in group if fact.reminded_change}
        if told and not (again and today in told):
            continue
        owner = str(records[file_id].owner_id)
        for fact in _first_days(group, today):
            if owner not in payments:
                payments[owner] = _Payments(db, owner, today)
            change = _change(db, fact, records[file_id], group, payments[owner])
            if change is not None:
                grouped[owner].append(change)
    return dict(grouped)


def _told_on(fact: DocumentFact) -> dt.date:
    stamp = cast(dt.datetime, fact.reminded_change)
    return instance_now(stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)).date()


def change_line(change: PaymentChange, locale: str | None) -> str:
    """Return one line about a change. A sensitive letter is not named, and neither are its amounts."""
    language = locale or "en"
    date = format_date(change.day, language)
    if is_sensitive(change.record):
        return translate("payment_change.private", locale, date=date)
    values = {
        "date": date,
        "name": change.name,
        "new": shown_money(change.new_cents, str(change.fact.currency or "EUR"), language),
        "kind": translate(f"payment_change.{change.kind}", locale),
    }
    if change.old_cents is None:
        return translate("payment_change.line_new", locale, **values)
    old = shown_money(change.old_cents, str(change.fact.currency or "EUR"), language)
    return translate("payment_change.line", locale, old=old, **values)


def _tell(db: Session, owner_id: str, changes: list[PaymentChange]) -> None:
    locale = language_of_owner(db, owner_id)
    count = len(changes)
    suffix = "one" if count == 1 else "many"
    lines = [f"- {change_line(change, locale)}" for change in changes[:MAX_LISTED]]
    if count > MAX_LISTED:
        lines.append(translate("reminders.more", locale, count=count - MAX_LISTED))
    base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    path = f"/files/{changes[0].record.id}" if count == 1 else "/upcoming"
    lines += [translate("payment_change.hint", locale), f"{base}{path}"]
    notify_owner(
        db,
        owner_id,
        title=translate(f"payment_change.title_{suffix}", locale, count=count),
        detail="\n".join(lines),
        push_key=f"payment_change.push_{suffix}",
        count=count,
    )


def send_payment_changes(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Remind every owner once about payments whose amount they have to change. Safe to repeat. Returns counts only."""
    local = instance_now(now)
    if local.hour < REMINDER_HOUR:
        return {"owners": 0, "changes": 0}
    owners = told = 0
    for owner_id, changes in payment_changes(db, local.date()).items():
        try:
            _tell(db, owner_id, changes)
        except Exception as exc:  # noqa: BLE001 - one owner must not stop the others
            logger.warning("Reminder about a changed payment failed for one owner (%s)", type(exc).__name__)
            continue
        for change in changes:
            change.fact.reminded_change = local.astimezone(dt.timezone.utc)
        db.commit()
        owners += 1
        told += len(changes)
    return {"owners": owners, "changes": told}
