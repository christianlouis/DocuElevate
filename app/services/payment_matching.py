"""Payments and their receipts (#1606): run the rules on a person's own data, link, undo, and list what is missing.

Lines belong to the owner of the account alone, so only this person's own documents are matched with them; documents
that others share with the person stay out.  The lists are a preparation for the tax adviser, no bookkeeping.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from collections import defaultdict
from collections.abc import Iterable
from typing import Any, cast

from sqlalchemy import func
from sqlalchemy.orm import Query, Session, load_only

from app.models import (
    BankLine,
    DocumentFact,
    FileRecord,
    FinancialAccount,
    FinancialAccountDocument,
    PaymentLink,
    TaxItem,
)
from app.services.same_tasks import follow, twins
from app.utils.attention_items import KIND_FACT_DUE, close_for_file, reopen_fact_due
from app.utils.document_facts import only_payment, valid_iban
from app.utils.encryption import decrypt_value
from app.utils.financial_accounts import mask
from app.utils.learned_identifiers import digest
from app.utils.paperless_fields import document_date
from app.utils.payment_rules import SUM_DAYS, Payment, Receipt, copies, match, similar, words
from app.utils.upcoming import invalidate_upcoming_counts

logger = logging.getLogger(__name__)

LINKED = "linked"
SUGGESTED = "suggested"
REJECTED = "rejected"
BUSINESS = "business"
#: ``answered_via`` of a question that a payment closed.
CHANNEL = "payment"
MAX_ROWS = 2000
MAX_CANDIDATES = 10
CANDIDATE_DAYS = 90
_CHUNK = 500


class PaymentError(ValueError):
    """The request does not fit the data; ``code`` names the reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _metadata(record: FileRecord) -> dict[str, Any]:
    try:
        data = json.loads(cast(str, record.ai_metadata) or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _day(value: str | None) -> dt.date | None:
    try:
        return dt.date.fromisoformat(value) if value else None
    except ValueError:
        return None


def own_receipts(db: Session, owner: str) -> Query:
    """The person's own documents that can be a receipt: everything but bank statements."""
    statements = db.query(FinancialAccountDocument.file_id).filter(FinancialAccountDocument.owner_id == owner)
    return own_documents(db, owner).filter(FileRecord.id.notin_(statements))


def own_documents(db: Session, owner: str) -> Query:
    """The person's own documents without copies, and without the (large) text columns."""
    return (
        db.query(FileRecord)
        .options(
            load_only(
                FileRecord.id,
                FileRecord.owner_id,
                FileRecord.ai_metadata,
                FileRecord.document_title,
                FileRecord.original_filename,
                FileRecord.original_file_path,
                FileRecord.processed_file_path,
            )
        )
        .filter(
            FileRecord.owner_id == owner,
            FileRecord.is_duplicate.is_(False),
            FileRecord.superseded_by_id.is_(None),
        )
    )


def _chunks(ids: Iterable[int]) -> Iterable[list[int]]:
    ordered = sorted(set(ids))
    return (ordered[i : i + _CHUNK] for i in range(0, len(ordered), _CHUNK))


def reference_numbers(value: Any) -> list[str]:
    """Split "GS-91; Bezug: RE-4711" into its numbers; one pattern for the whole text would never be found."""
    parts = re.split(r"[;,\n]", str(value or ""))
    return [number for part in parts if (number := part.rsplit(":", 1)[-1].strip())]


def _may_be_part_of_payment(db: Session, owner: str, receipt: Receipt) -> bool:
    """Is there a larger payment to the same party around this receipt, which may pay several receipts at once?"""
    if receipt.day is None:
        return False
    lines = db.query(BankLine).filter(
        BankLine.owner_id == owner,
        BankLine.no_receipt_needed.is_(False),
        BankLine.booking_date.between(
            receipt.day + dt.timedelta(days=SUM_DAYS[0]), receipt.day + dt.timedelta(days=SUM_DAYS[1])
        ),
        BankLine.amount_cents < -min(cents for _, cents in receipt.amounts),
    )
    return any(similar(words(line.counterparty, line.reference), receipt.words) for line in lines)


def _receipts(
    db: Session,
    owner: str,
    only: set[int] | None = None,
    amounts: set[int] | None = None,
    without_amount: bool = False,
) -> list[Receipt]:
    """Every own document with an amount, optionally limited to documents or to amounts in cents.

    *without_amount* adds receipts with a tax entry that names no amount, such as one in another currency.
    """
    facts: dict[int, list[DocumentFact]] = defaultdict(list)
    items: dict[int, list[TaxItem]] = defaultdict(list)
    fact_query = db.query(DocumentFact).filter(
        DocumentFact.owner_id == owner,
        DocumentFact.kind == "payment_due",
        DocumentFact.status != "dismissed",
        DocumentFact.amount_cents > 0,
    )
    item_query = db.query(TaxItem).filter(TaxItem.owner_id == owner, TaxItem.status != "rejected")
    if not without_amount:
        item_query = item_query.filter(TaxItem.amount_cents > 0)
    if only is not None:
        fact_query = fact_query.filter(DocumentFact.file_id.in_(only))
        item_query = item_query.filter(TaxItem.file_id.in_(only))
    if amounts is not None:
        fact_query = fact_query.filter(DocumentFact.amount_cents.in_(amounts))
        item_query = item_query.filter(TaxItem.amount_cents.in_(amounts))
    for fact in fact_query:
        facts[int(fact.file_id)].append(fact)
    for item in item_query:
        items[int(item.file_id)].append(item)
    found = []
    for ids in _chunks([*facts, *items]):
        for record in own_receipts(db, owner).filter(FileRecord.id.in_(ids)):
            file_id = int(record.id)
            metadata = _metadata(record)
            keys = set()
            for fact in facts[file_id]:
                iban = valid_iban(decrypt_value(str(fact.iban))) if fact.iban else None
                if iban:
                    keys.add(digest("account", iban))
            names = [metadata.get("correspondent"), metadata.get("absender"), *(f.payee for f in facts[file_id])]
            numbers = [
                *reference_numbers(metadata.get("reference_number")),
                *(f.payment_reference for f in facts[file_id]),
            ]
            dues = [cast(dt.date, f.due_date) for f in facts[file_id] if f.due_date]
            found.append(
                Receipt(
                    id=file_id,
                    amounts=frozenset(
                        [(str(f.currency or "EUR"), int(f.amount_cents)) for f in facts[file_id]]
                        + [("EUR", int(i.amount_cents)) for i in items[file_id] if i.amount_cents]
                    ),
                    day=_day(document_date(metadata)),
                    due=min(dues) if dues else None,
                    names=tuple(str(n) for n in names if n and str(n).lower() != "unknown"),
                    numbers=tuple(str(n) for n in numbers if n),
                    iban_keys=frozenset(keys),
                )
            )
    return found


def scanned_twice(db: Session, owner: str, ids: Iterable[int]) -> dict[int, int]:
    """Map documents of *ids* that show the same invoice as an earlier one of *ids* to that one."""
    return copies(_receipts(db, owner, only=set(ids)))


def own_number_hashes(db: Session, owner: str) -> set[str]:
    rows = db.query(FinancialAccount.number_hash).filter(
        FinancialAccount.owner_id == owner, FinancialAccount.number_hash.isnot(None)
    )
    return {str(row[0]) for row in rows}


def is_transfer(line: BankLine, own: set[str]) -> bool:
    """Money moved between the person's own accounts."""
    return bool(line.counterparty_key) and str(line.counterparty_key) in own


def _live_links(db: Session, owner: str) -> Query:
    """Links that still hold: the document must belong to the same person."""
    return (
        db.query(PaymentLink)
        .join(FileRecord, FileRecord.id == PaymentLink.file_id)
        .filter(PaymentLink.owner_id == owner, FileRecord.owner_id == owner)
    )


def _payment_of(db: Session, line: BankLine, file_id: int) -> DocumentFact | None:
    """Return the open payment of a document that *line* paid (#1939).

    Only money that left the account counts, with the same amount and currency.  A document that names several
    payments has none, also when only one of them is still open: nobody knows which instalment this was.
    """
    fact = only_payment(db, file_id)
    if fact is None or fact.amount_cents is None or int(fact.amount_cents) != -int(line.amount_cents):
        return None
    if str(fact.currency or "EUR") != str(line.currency):
        return None
    payments = db.query(DocumentFact.id).filter(
        DocumentFact.file_id == file_id, DocumentFact.kind == "payment_due", DocumentFact.status != "dismissed"
    )
    return fact if payments.count() == 1 else None


def _close_fact(db: Session, line: BankLine, file_id: int) -> bool:
    """Mark the payment of a document done because *line* paid it, and close its question; says whether it did."""
    fact = _payment_of(db, line, file_id)
    if fact is None:
        return False
    others = twins(db, fact)
    fact.status = "done"  # first: a change of the status clears the two columns below
    fact.resolved_at = dt.datetime.now(dt.timezone.utc)
    fact.paid_on, fact.paid_line_id = line.booking_date, line.id
    follow(db, fact, others, None, CHANNEL)
    close_for_file(db, KIND_FACT_DUE, file_id, channel=CHANNEL, match={"fact_id": fact.id})
    invalidate_upcoming_counts(cast("str | None", fact.owner_id))
    return True


def _close_facts(db: Session, pairs: Iterable[tuple[BankLine, int]]) -> None:
    """Close the payments of documents and the letters' matters in which nothing else is open (#1940)."""
    from app.services.payment_reminders import close_paid

    closed = [file_id for line, file_id in pairs if _close_fact(db, line, file_id)]
    db.flush()
    if closed:
        close_paid(db, closed)
        db.flush()


def _open_facts(db: Session, line: BankLine, file_ids: Iterable[int]) -> None:
    """Open the payments again that *line* closed; what a person closed or changed since stays as it is."""
    facts = db.query(DocumentFact).filter(
        DocumentFact.file_id.in_(set(file_ids)), DocumentFact.paid_line_id == line.id, DocumentFact.status == "done"
    )
    from app.services.payment_reminders import reopen_unpaid

    opened = {int(fact.id): fact for fact in facts}
    for fact in list(opened.values()):  # and the other letters of the same task, which it closed as well
        opened |= {int(one.id): one for one in twins(db, fact) if one.paid_line_id == line.id}
    for fact in opened.values():
        fact.status, fact.resolved_at = "open", None
        reopen_fact_due(db, fact, CHANNEL)
        invalidate_upcoming_counts(cast("str | None", fact.owner_id))
    if opened:
        reopen_unpaid(db, [int(fact.file_id) for fact in opened.values()])


def run(db: Session, owner: str, file_id: int | None = None) -> dict[str, int]:
    """Match what has no receipt yet; the caller commits.  Can run as often as you like.

    A certain match also closes the payment reminder of the document.

    Args:
        db: Database session.
        owner: Whose lines and documents.
        file_id: Only look at the payments with an amount of this new document.

    Returns:
        How many links were made (``linked``) and how many are ``suggested``.
    """
    counts = {LINKED: 0, SUGGESTED: 0}
    amounts: set[int] | None = None
    if file_id is not None:
        new = [r for r in _receipts(db, owner, only={file_id}) if r.amounts]
        if not new:
            return counts
        # Several receipts in one payment need the whole picture; else the payments with this amount are enough.
        if not any(_may_be_part_of_payment(db, owner, r) for r in new):
            amounts = {cents for r in new for _, cents in r.amounts}
    lines = db.query(BankLine).filter(BankLine.owner_id == owner, BankLine.no_receipt_needed.is_(False))
    if amounts is not None:
        lines = lines.filter(BankLine.amount_cents.in_(amounts | {-cents for cents in amounts}))
    rows = lines.all()
    if not rows:
        return counts
    links = db.query(PaymentLink).filter(PaymentLink.owner_id == owner).all()
    done_lines = {int(x.line_id) for x in links if x.status == LINKED}
    done_files = {int(x.file_id) for x in links if x.status == LINKED}
    refused = {(int(x.line_id), int(x.file_id)) for x in links if x.status == REJECTED}
    own = own_number_hashes(db, owner)
    payments = [
        Payment(
            id=int(line.id),
            day=cast(dt.date, line.booking_date),
            cents=int(line.amount_cents),
            currency=str(line.currency),
            name=cast("str | None", line.counterparty),
            text=cast("str | None", line.reference),
            iban_key=cast("str | None", line.counterparty_key),
        )
        for line in rows
        if line.id not in done_lines and not is_transfer(line, own)
    ]
    receipts = [r for r in _receipts(db, owner, amounts=amounts) if r.id not in done_files]
    wanted = {(m.payment_id, m.receipt_id): m for m in match(payments, receipts, refused)}
    # Suggestions are worked out anew; one that no longer fits goes away.
    seen = {p.id for p in payments}
    by_id = {int(line.id): line for line in rows}
    paid: list[tuple[int, int]] = []
    for link in links:
        if link.status != SUGGESTED:
            continue
        again = wanted.pop((int(link.line_id), int(link.file_id)), None)
        if again is not None:
            link.status, link.rule = (LINKED if again.certain else SUGGESTED), again.rule
            counts[str(link.status)] += 1
            if again.certain:
                paid.append((again.payment_id, again.receipt_id))
        elif amounts is None or (int(link.line_id) in seen and link.rule != "sum"):
            db.delete(link)
    for found in wanted.values():
        status = LINKED if found.certain else SUGGESTED
        db.add(
            PaymentLink(
                owner_id=owner,
                line_id=found.payment_id,
                file_id=found.receipt_id,
                status=status,
                rule=found.rule,
            )
        )
        counts[status] += 1
        if found.certain:
            paid.append((found.payment_id, found.receipt_id))
    db.flush()
    _close_facts(db, [(by_id[line_id], paid_file) for line_id, paid_file in paid])
    return counts


def close_linked_earlier(db: Session, owner: str, *, apply: bool) -> dict[str, Any]:
    """Close the payment reminders of invoices whose payment was linked before links did that themselves (#1970).

    The rule is the one for new links.  A reminder that somebody opened again stays open, so this can run as often
    as you like.  Without *apply* nothing changes.  With it the caller commits.

    Args:
        db: Database session.
        owner: Whose links and documents.
        apply: Close the reminders instead of only listing them.

    Returns:
        How many links were looked at, how many reminders stay open because somebody opened them again, and the
        documents whose reminder is (or would be) closed, without amounts and names.
    """
    links = (
        _live_links(db, owner)
        .join(BankLine, BankLine.id == PaymentLink.line_id)
        .filter(PaymentLink.status == LINKED, BankLine.owner_id == owner)
        .with_entities(BankLine, PaymentLink.file_id)
        .order_by(BankLine.booking_date, BankLine.id, PaymentLink.file_id)
        .all()
    )
    pairs: dict[int, BankLine] = {}
    reopened: set[int] = set()
    for line, file_id in links:
        fact = None if file_id in pairs else _payment_of(db, line, int(file_id))
        if fact is None:
            continue
        if fact.reopened_at is not None:
            reopened.add(int(file_id))
        else:
            pairs[int(file_id)] = line
    if apply:
        _close_facts(db, [(line, file_id) for file_id, line in pairs.items()])
    return {
        "dry_run": not apply,
        "links": len(links),
        "reopened": len(reopened),
        "closed": len(pairs),
        "documents": [
            {"file_id": file_id, "line_id": int(line.id), "paid_on": cast(dt.date, line.booking_date).isoformat()}
            for file_id, line in pairs.items()
        ],
    }


# --- What the person decides ---------------------------------------------------------------------------------------


def owned_line(db: Session, owner: str, line_id: int) -> BankLine | None:
    """The person's own line, or None."""
    return db.query(BankLine).filter(BankLine.id == line_id, BankLine.owner_id == owner).first()


def link(db: Session, line: BankLine, file_ids: list[int]) -> None:
    """Link own documents with a line by hand.  Other suggestions for the line or the documents go away.

    Raises:
        PaymentError: ``document_not_found`` when a document is not a receipt of this person.
    """
    owner, wanted = str(line.owner_id), set(file_ids)
    if own_receipts(db, owner).filter(FileRecord.id.in_(wanted)).count() != len(wanted):
        raise PaymentError("document_not_found")
    db.query(PaymentLink).filter(
        PaymentLink.owner_id == owner,
        PaymentLink.status == SUGGESTED,
        (PaymentLink.line_id == line.id) | PaymentLink.file_id.in_(wanted),
    ).delete(synchronize_session=False)
    existing = {
        int(x.file_id): x
        for x in db.query(PaymentLink).filter(PaymentLink.line_id == line.id, PaymentLink.file_id.in_(wanted))
    }
    for file_id in sorted(wanted):
        row = existing.get(file_id) or PaymentLink(owner_id=owner, line_id=line.id, file_id=file_id)
        row.status, row.rule = LINKED, "user"
        db.add(row)
    line.no_receipt_needed = False
    db.flush()
    _close_facts(db, [(line, file_id) for file_id in sorted(wanted)])


def accept(db: Session, line: BankLine) -> int:
    """Say yes to everything suggested for a line; returns how many documents that were."""
    rows = _live_links(db, str(line.owner_id)).filter(PaymentLink.line_id == line.id, PaymentLink.status == SUGGESTED)
    accepted = rows.all()
    for row in accepted:
        row.status = LINKED
    db.flush()
    _close_facts(db, [(line, int(row.file_id)) for row in accepted])
    return len(accepted)


def undo(db: Session, line: BankLine, file_id: int | None = None) -> int:
    """Refuse the suggestions or undo the links of a line; these pairs are not proposed again.

    Payment reminders that this line closed are open again.
    """
    rows = db.query(PaymentLink).filter(PaymentLink.line_id == line.id, PaymentLink.status != REJECTED)
    if file_id is not None:
        rows = rows.filter(PaymentLink.file_id == file_id)
    refused = rows.all()
    for row in refused:
        row.status = REJECTED
    _open_facts(db, line, [int(row.file_id) for row in refused])
    db.flush()
    return len(refused)


def candidates(db: Session, line: BankLine) -> list[dict[str, Any]]:
    """Documents that could belong to a line, best first: equal amount, then a similar sender near the date."""
    owner = str(line.owner_id)
    taken = {
        int(row[0])
        for row in db.query(PaymentLink.file_id).filter(PaymentLink.owner_id == owner, PaymentLink.status == LINKED)
    }
    day, cents = cast(dt.date, line.booking_date), abs(int(line.amount_cents))
    who = words(cast("str | None", line.counterparty), cast("str | None", line.reference))
    ranked = []
    for receipt in _receipts(db, owner, without_amount=True):
        distance = receipt.distance(day)
        if receipt.id in taken or distance is None or distance > CANDIDATE_DAYS:
            continue
        same_amount = any(amount == cents for _, amount in receipt.amounts)
        same_name = similar(who, receipt.words)
        if same_amount or same_name:
            ranked.append((not (same_amount and same_name), not same_amount, distance, receipt.id))
    ids = [file_id for *_, file_id in sorted(ranked)[:MAX_CANDIDATES]]
    views = document_views(db, owner, ids)
    return [views[file_id] for file_id in ids if file_id in views]


# --- Lists -----------------------------------------------------------------------------------------------------------


def document_views(db: Session, owner: str, ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    wanted = set(ids)
    amounts = {r.id: max(cents for _, cents in r.amounts) for r in _receipts(db, owner, only=wanted)} if wanted else {}
    views = {}
    for chunk in _chunks(wanted):
        for record in own_receipts(db, owner).filter(FileRecord.id.in_(chunk)):
            metadata = _metadata(record)
            sender = metadata.get("correspondent")
            views[int(record.id)] = {
                "file_id": int(record.id),
                "date": document_date(metadata),
                "sender": sender if isinstance(sender, str) and sender.strip().lower() != "unknown" else "",
                "title": record.document_title or metadata.get("title") or record.original_filename or f"#{record.id}",
                "amount_cents": amounts.get(int(record.id)),
            }
    return views


def account_name(account: FinancialAccount) -> str:
    """How a list names an account: its label or institution, and the last four characters."""
    parts = [str(account.label or account.institution or ""), mask(cast("str | None", account.number_last4)) or ""]
    return " ".join(part for part in parts if part) or f"#{account.id}"


def business_items(db: Session, owner: str, year: int) -> dict[int, list[TaxItem]]:
    """The person's business tax entries of a year by document, without rejected ones."""
    found: dict[int, list[TaxItem]] = defaultdict(list)
    query = db.query(TaxItem).filter(
        TaxItem.owner_id == owner,
        TaxItem.tax_year == year,
        TaxItem.purpose == BUSINESS,
        TaxItem.status != "rejected",
        TaxItem.person_owner_id.is_(None) | (TaxItem.person_owner_id == owner),
    )
    for item in query.order_by(TaxItem.id):
        found[int(item.file_id)].append(item)
    receipts: set[int] = set()  # copies, replaced scans, statements and documents given away do not count
    for ids in _chunks(found):
        receipts |= {
            int(r[0]) for r in own_receipts(db, owner).filter(FileRecord.id.in_(ids)).with_entities(FileRecord.id)
        }
    return {file_id: rows for file_id, rows in found.items() if file_id in receipts}


def open_suggestions(db: Session, owner: str) -> dict[int, int]:
    """How many payments of each year wait for a yes or no, newest year first; the same ones :func:`overview` lists."""
    receipts = own_receipts(db, owner).with_entities(FileRecord.id)
    links = db.query(PaymentLink.line_id).filter(PaymentLink.owner_id == owner, PaymentLink.file_id.in_(receipts))
    year = func.extract("year", BankLine.booking_date)
    rows = (
        db.query(year, func.count(BankLine.id))
        .join(FinancialAccount, FinancialAccount.id == BankLine.account_id)
        .filter(
            BankLine.owner_id == owner,
            FinancialAccount.owner_id == owner,
            FinancialAccount.status != "ignored",
            BankLine.id.in_(links.filter(PaymentLink.status == SUGGESTED)),
            BankLine.id.notin_(links.filter(PaymentLink.status == LINKED)),
        )
        .group_by(year)
    )
    return dict(sorted(((int(found), int(count)) for found, count in rows), reverse=True))


def missing_receipts(
    db: Session, owner: str, year: int, month: int | None = None, limit: int = 100, offset: int = 0
) -> dict[str, Any]:
    """What an assistant or a script may know about payments without a receipt (#1805).

    Only date, amount and payee.  The reference text, the accounts, private payments and money that came in stay out.
    ``waiting_for_user`` counts business payments whose suggested receipt the person has not accepted yet.
    """
    view = overview(db, owner, year, f"{year:04d}-{month:02d}" if month else None)
    waiting = [row for row in view["suggested"] if row["business"] and row["amount_cents"] < 0]
    page = view["missing"][offset : offset + limit]
    end, total = offset + len(page), len(view["missing"])
    return {
        "year": year,
        "month": month,
        "has_bank_lines": view["has_lines"],
        "has_business_account": bool(view["business_accounts"]),
        "total": total,
        "next_offset": end if page and end < total else None,
        "payments": [
            {
                "date": row["date"],
                "amount_cents": row["amount_cents"],
                "currency": row["currency"],
                "payee": row["counterparty"],
            }
            for row in page
        ],
        "waiting_for_user": len(waiting),
    }


def overview(db: Session, owner: str, year: int, month: str | None = None) -> dict[str, Any]:
    """The lists of a year (or one ``YYYY-MM`` of it).

    ``suggested`` and ``matched`` cover all accounts.  ``missing`` holds money that left a business account without a
    receipt, without transfers between own accounts.  ``unpaid`` holds business receipts without a payment.
    """
    first, end = dt.date(year, 1, 1), dt.date(year + 1, 1, 1)
    if month:
        first = dt.date(year, int(month[5:7]), 1)
        end = dt.date(first.year + first.month // 12, first.month % 12 + 1, 1)
    accounts = {
        int(a.id): a
        for a in db.query(FinancialAccount).filter(
            FinancialAccount.owner_id == owner, FinancialAccount.status != "ignored"
        )
    }
    lines = (
        db.query(BankLine)
        .filter(
            BankLine.owner_id == owner,
            BankLine.booking_date >= first,
            BankLine.booking_date < end,
            BankLine.account_id.in_(accounts),
        )
        .order_by(BankLine.booking_date.desc(), BankLine.id.desc())
        .all()
    )
    links: dict[int, list[PaymentLink]] = defaultdict(list)
    spoken_for: set[int] = set()  # linked, or waiting for a yes under "suggested"
    for row in _live_links(db, owner).filter(PaymentLink.status != REJECTED):
        links[int(row.line_id)].append(row)
        spoken_for.add(int(row.file_id))
    business = business_items(db, owner, year)
    in_lines = [int(row.file_id) for line in lines for row in links.get(int(line.id), [])]
    unpaid_ids = [file_id for file_id in business if file_id not in spoken_for]
    documents = document_views(db, owner, [*in_lines, *unpaid_ids])
    own = own_number_hashes(db, owner)
    matched, suggested, missing, not_needed = [], [], [], []
    for line in lines:
        account = accounts[int(line.account_id)]
        rows = [row for row in links.get(int(line.id), []) if int(row.file_id) in documents]
        view = {
            "line_id": int(line.id),
            "account": account_name(account),
            "account_id": int(account.id),
            "business": account.purpose == BUSINESS,
            "date": line.booking_date.isoformat(),
            "amount_cents": int(line.amount_cents),
            "currency": line.currency,
            "counterparty": line.counterparty,
            "reference": line.reference,
        }
        done = [row for row in rows if row.status == LINKED]
        if rows:
            shown = done or rows
            view["rule"] = shown[0].rule
            view["documents"] = [documents[int(row.file_id)] for row in shown]
            (matched if done else suggested).append(view)
        elif line.no_receipt_needed:
            not_needed.append(view)
        elif account.purpose == BUSINESS and int(line.amount_cents) < 0 and not is_transfer(line, own):
            missing.append(view)
    unpaid = [
        {**documents[file_id], "confirmed": any(i.status == "confirmed" for i in business[file_id])}
        for file_id in unpaid_ids
        if file_id in documents and (not month or (documents[file_id]["date"] or "")[:7] == month)
    ]
    unpaid.sort(key=lambda d: (d["date"] or "", d["file_id"]), reverse=True)
    lists = {
        "suggested": suggested,
        "missing": missing,
        "unpaid": unpaid,
        "matched": matched,
        "not_needed": not_needed,
    }
    return {
        "year": year,
        "month": month,
        "has_lines": bool(lines) or db.query(BankLine.id).filter(BankLine.owner_id == owner).first() is not None,
        "business_accounts": [account_name(a) for a in accounts.values() if a.purpose == BUSINESS],
        "summary": {
            **{name: len(rows) for name, rows in lists.items()},
            "missing_cents": sum(row["amount_cents"] for row in missing),
        },
        **{name: rows[:MAX_ROWS] for name, rows in lists.items()},
    }
