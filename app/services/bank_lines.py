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
from datetime import date, timedelta
from typing import Any, cast

from sqlalchemy.orm import Session

from app.models import BankLine, FileRecord, FinancialAccount, FinancialAccountDocument
from app.services.fints_client import Line
from app.utils.bank_statement_pdf import read_pdf
from app.utils.financial_accounts import number_key
from app.utils.learned_identifiers import digest

logger = logging.getLogger(__name__)

#: How far apart booking and value date can be when two sources name different days for one payment.
DATE_SLACK_DAYS = 10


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

    Args:
        db: Database session; the caller commits.
        record: The statement; it has to be linked to an account of its owner.
        path: The PDF on disk.

    Returns:
        ``status`` (``read``, ``no_lines``, ``unproven`` or ``not_linked``) and the number of ``new`` lines.
    """
    link = db.query(FinancialAccountDocument).filter(FinancialAccountDocument.file_id == record.id).first()
    linked = db.get(FinancialAccount, link.account_id) if link else None
    if linked is None or linked.owner_id != record.owner_id or linked.status != "confirmed":
        return {"status": "not_linked", "new": 0}
    statement = read_pdf(path)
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
            "source": row.source,
            "file_id": row.file_id,
        }
        for row in rows
    ]
