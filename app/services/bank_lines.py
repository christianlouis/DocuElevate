"""Booked lines of an account: store them without duplicates, read them from a statement PDF, list a month (#1632).

The same payment can arrive several times: from the bank over FinTS, in a CSV export and on the statement PDF.  Within
one source two lines are the same when date, amount and texts are equal.  Between sources the texts differ, so there
date and amount decide, counted: two equal amounts on one day stay two lines.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, cast

from sqlalchemy.orm import Session, load_only

from app.models import BankLine, FileRecord, FinancialAccount, FinancialAccountDocument
from app.services.fints_client import Line
from app.utils.ai_consent import ai_enabled_file_condition
from app.utils.ai_provider import is_ai_provider_configured
from app.utils.bank_statement_pdf import Statement, read_pdf, read_recognised_text
from app.utils.financial_accounts import number_key
from app.utils.learned_identifiers import digest
from app.utils.protection import LEVEL_E
from app.utils.user_ai import effective_ai_config

logger = logging.getLogger(__name__)

#: How far apart booking and value date can be when two sources name different days for one payment.
DATE_SLACK_DAYS = 10
#: States of a statement that the AI still works on, and how long that can take.
QUEUED, READING = "queued", "reading"
WAITING = (QUEUED, READING)
LOST_AFTER = timedelta(minutes=20)
MAX_UNREAD = 120
#: Statements queued by one click; the button can be used again for the rest.
MAX_STATEMENTS = 120


def _identity(line: Line | BankLine) -> str:
    """What makes a line the same line. Spaces do not count: how a bank's text is joined may improve over time."""
    texts = ["".join((text or "").split()) for text in (line.counterparty, line.reference)]
    return json.dumps([line.booking_date.isoformat(), line.amount_cents, line.currency, *texts])


def _days(line: Line | BankLine) -> set[date]:
    return {cast(date, day) for day in (line.booking_date, line.value_date) if day}


def _match(
    db: Session, account: FinancialAccount, lines: list[Line], source: str, file_id: int | None
) -> tuple[list[tuple[Line, BankLine]], list[tuple[Line, BankLine]], list[Line], set[str]]:
    """Return (same line again, same payment from another source, new lines, hashes in use)."""
    slack = timedelta(days=DATE_SLACK_DAYS)
    first = min(min(_days(line)) for line in lines) - slack
    rows = (
        db.query(BankLine)
        .filter(BankLine.account_id == account.id, BankLine.booking_date >= first)
        .order_by(BankLine.id)
        .all()
    )
    hashes = {str(row.line_hash) for row in rows}
    exact: dict[str, list[BankLine]] = defaultdict(list)
    for row in rows:
        exact[_identity(row)].append(row)
    same, rest = [], []
    for line in lines:
        twins = exact[_identity(line)]
        if twins:
            same.append((line, twins.pop(0)))
        else:
            rest.append(line)
    # The file is the same or the source another one: then equal day and amount mean the same payment.
    free: dict[tuple[int, str], list[BankLine]] = defaultdict(list)
    for row in (row for group in exact.values() for row in group):
        if row.source != source or (file_id is not None and row.file_id == file_id):
            free[int(row.amount_cents), str(row.currency)].append(row)
    other, new = [], []
    for line in rest:
        candidates = free[line.amount_cents, line.currency]
        found = next((row for row in candidates if row.booking_date == line.booking_date), None) or next(
            (row for row in candidates if _days(row) & _days(line)), None
        )
        if found is None:
            new.append(line)
        else:
            candidates.remove(found)
            other.append((line, found))
    return same, other, new, hashes


def count_new(db: Session, account: FinancialAccount, lines: list[Line], source: str) -> int:
    """Return how many of *lines* :func:`store_lines` would add."""
    return len(_match(db, account, lines, source, None)[2]) if lines else 0


def store_lines(
    db: Session, account: FinancialAccount, lines: list[Line], source: str = "fints", file_id: int | None = None
) -> int:
    """Add the lines that are not there yet and return how many were new.

    A line that is already there takes over the newly read texts if only their spaces differ.  When a statement
    document contains a line that came from elsewhere, the line remembers the document.
    """
    if not lines:
        return 0
    same, other, new, hashes = _match(db, account, lines, source, file_id)
    for line, row in same:
        row.counterparty, row.reference = line.counterparty, line.reference
    for line, row in [*same, *other]:
        if file_id is not None and row.file_id is None:
            row.file_id = file_id
        if line.counterparty_iban and not row.counterparty_key:
            row.counterparty_key = digest("account", line.counterparty_iban)
        if line.payment_kind and not row.payment_kind:
            row.payment_kind = line.payment_kind
    for line in new:
        key, number = _identity(line), 0
        while (found := hashlib.sha256(f"{key}#{number}".encode()).hexdigest()) in hashes:
            number += 1
        hashes.add(found)
        db.add(
            BankLine(
                account_id=account.id,
                owner_id=account.owner_id,
                booking_date=line.booking_date,
                value_date=line.value_date,
                amount_cents=line.amount_cents,
                currency=line.currency,
                counterparty=line.counterparty,
                reference=line.reference,
                counterparty_key=digest("account", line.counterparty_iban) if line.counterparty_iban else None,
                payment_kind=line.payment_kind,
                source=source,
                file_id=file_id,
                line_hash=found,
            )
        )
    db.flush()
    return len(new)


# --- Statement documents -----------------------------------------------------------------------------------------


def read_statement(db: Session, record: FileRecord, path: str) -> dict[str, Any]:
    """Read the lines of a filed statement PDF by rule and store them with the document as their source.

    A scan has no text layer of its own, so its recognised text is tried when the PDF gives nothing.

    Args:
        db: Database session; the caller commits.
        record: The statement; it has to be linked to an account of its owner.
        path: The PDF on disk.

    Returns:
        ``status`` (``read``, ``no_lines``, ``unproven`` or ``not_linked``) and the number of ``new`` lines.
    """
    if statement_account(db, record) is None:
        return {"status": "not_linked", "new": 0}
    statement = read_pdf(path)
    if not statement.blocks and record.ocr_text:
        recognised = read_recognised_text(str(record.ocr_text))
        if recognised.blocks or not statement.unproven:
            statement = recognised
    return store_statement(db, record, statement)


def statements_to_read(db: Session, account: FinancialAccount) -> list[int]:
    """Return the filed statements of *account* that no line comes from yet, newest first."""
    done = db.query(BankLine.file_id).filter(BankLine.owner_id == account.owner_id, BankLine.file_id.isnot(None))
    rows = (
        db.query(FinancialAccountDocument.file_id)
        .filter(
            FinancialAccountDocument.account_id == account.id,
            FinancialAccountDocument.owner_id == account.owner_id,
            FinancialAccountDocument.file_id.notin_(done),
        )
        .order_by(FinancialAccountDocument.statement_month.desc(), FinancialAccountDocument.id.desc())
        .limit(MAX_STATEMENTS)
    )
    return [int(row[0]) for row in rows]


def statement_account(db: Session, record: FileRecord) -> FinancialAccount | None:
    """Return the owner's confirmed account that the document is a statement of."""
    link = db.query(FinancialAccountDocument).filter(FinancialAccountDocument.file_id == record.id).first()
    linked = db.get(FinancialAccount, link.account_id) if link else None
    if linked is None or linked.owner_id != record.owner_id or linked.status != "confirmed":
        return None
    return linked


def store_statement(db: Session, record: FileRecord, statement: Statement) -> dict[str, Any]:
    """Store what was read from *record* in the owner's confirmed accounts; the result is that of read_statement."""
    linked = statement_account(db, record)
    if linked is None:
        return {"status": "not_linked", "new": 0}
    new = stored = 0
    for block in statement.blocks:
        account: FinancialAccount | None = linked
        if block.ambiguous:
            continue
        if block.iban:
            try:
                key = number_key(block.iban)[0]
            except ValueError:
                continue
            if key != linked.number_hash:
                account = (
                    db.query(FinancialAccount)
                    .filter(
                        FinancialAccount.owner_id == record.owner_id,
                        FinancialAccount.number_hash == key,
                        FinancialAccount.status == "confirmed",
                    )
                    .first()
                )
        if account is not None:
            new += store_lines(db, account, block.lines, "pdf", int(record.id))
            stored += 1
    status = "read" if stored else "unproven" if statement.unproven else "no_lines"
    return {"status": status, "new": new}


# --- Reading with AI, one statement at a time and only after a click (#1804) ---------------------------------------


def has_lines(db: Session, record: FileRecord) -> bool:
    """Whether transactions of this statement are known."""
    return db.query(BankLine.id).filter(BankLine.file_id == record.id).first() is not None


def is_waiting(link: FinancialAccountDocument, now: datetime | None = None) -> bool:
    """Whether the AI is at it. A run that was lost counts as over after a while, so the button works again."""
    if link.ai_state not in WAITING or link.ai_asked_at is None:
        return False
    asked = cast(datetime, link.ai_asked_at)
    asked = asked if asked.tzinfo else asked.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - asked < LOST_AFTER


def ai_is_set_up(db: Session, account: FinancialAccount) -> bool:
    """Whether there is an AI to ask: the instance's, or the person's or their Tribe's own key."""
    if is_ai_provider_configured():
        return True
    try:
        return effective_ai_config(str(account.owner_id), db=db) is not None
    except RuntimeError:  # an own key that cannot be read
        return False


def unread_statements(db: Session, account: FinancialAccount) -> list[dict[str, Any]]:
    """Return the account's statements without transactions, newest first, and whether AI may read each of them.

    ``ai`` is ``yes``, ``off`` (the choice of the person, the Tribe or the source, or no AI is set up) or
    ``protected`` (level E); ``state`` is ``waiting``, the reason why the last try gave nothing, or None.
    """
    rows = (
        db.query(FinancialAccountDocument, FileRecord, ai_enabled_file_condition(db).label("allowed"))
        .join(FileRecord, FileRecord.id == FinancialAccountDocument.file_id)
        .options(
            load_only(
                FileRecord.id, FileRecord.document_title, FileRecord.original_filename, FileRecord.protection_level
            )
        )
        .filter(
            FinancialAccountDocument.account_id == account.id,
            FinancialAccountDocument.owner_id == account.owner_id,
            FileRecord.owner_id == account.owner_id,
            FileRecord.id.notin_(
                db.query(BankLine.file_id).filter(BankLine.owner_id == account.owner_id, BankLine.file_id.isnot(None))
            ),
        )
        .order_by(FinancialAccountDocument.statement_month.desc(), FinancialAccountDocument.id.desc())
        .limit(MAX_UNREAD)
        .all()
    )
    ready = bool(rows) and ai_is_set_up(db, account)
    return [
        {
            "file_id": record.id,
            "title": record.document_title or record.original_filename or f"#{record.id}",
            "month": link.statement_month,
            "ai": "protected" if record.protection_level == LEVEL_E else "yes" if ready and allowed else "off",
            "state": "waiting" if is_waiting(link) else "failed" if link.ai_state in WAITING else link.ai_state,
        }
        for link, record, allowed in rows
    ]


# --- Views -------------------------------------------------------------------------------------------------------


def months_with_lines(db: Session, account: FinancialAccount) -> list[str]:
    """Return the months (``YYYY-MM``) that have lines, newest first."""
    rows = db.query(BankLine.booking_date).filter(BankLine.account_id == account.id).distinct()
    return sorted({row[0].strftime("%Y-%m") for row in rows}, reverse=True)


def lines_of_month(db: Session, account: FinancialAccount, month: str) -> list[dict[str, Any]]:
    """Return the lines of one month, newest first."""
    first = date(int(month[:4]), int(month[5:7]), 1)
    end = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    rows = (
        db.query(BankLine)
        .filter(BankLine.account_id == account.id, BankLine.booking_date >= first, BankLine.booking_date < end)
        .order_by(BankLine.booking_date.desc(), BankLine.id.desc())
        .all()
    )
    return [
        {
            "id": row.id,
            "booking_date": row.booking_date.isoformat(),
            "value_date": row.value_date.isoformat() if row.value_date else None,
            "amount_cents": row.amount_cents,
            "currency": row.currency,
            "counterparty": row.counterparty,
            "reference": row.reference,
            "payment_kind": row.payment_kind,
            "source": row.source,
            "file_id": row.file_id,
        }
        for row in rows
    ]
