"""The package for the tax adviser (#1618): business payments of a year with their receipts, as one ZIP.

What goes in was decided by the maintainer on 2026-12-22: every line of the business accounts, and from private accounts
only payments that have a business receipt.  Nothing else about a private account leaves DocuElevate this way.
A statement PDF goes in only if everything in it belongs to business accounts.  Only confirmed receipts and links
count; suggestions stay out.  File names and headings are German, as in the other exports for German tax advisers.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import secrets
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankLine, FileRecord, FinancialAccount, FinancialAccountDocument, PaymentLink, TaxExport
from app.services import payment_matching as pm
from app.utils.filename_utils import sanitize_filename
from app.utils.tax_folder import csv_cell, money_text, simple_pdf, source_of, unique_name

INDEX_PDF = "Uebersicht.pdf"
PAYMENTS_CSV = "Zahlungen.csv"
MISSING_CSV = "Zahlungen_ohne_Beleg.csv"
UNPAID_CSV = "Belege_ohne_Zahlung.csv"
RECEIPTS_FOLDER = "Belege"
STATEMENTS_FOLDER = "Kontoauszuege"
MAX_ACCOUNTS_ON_INDEX = 20

_HEAD = ["Datum", "Wertstellung", "Konto", "Betrag", "Währung", "Name", "Verwendungszweck"]


@dataclass
class Package:
    """What goes into the ZIP."""

    accounts: dict[int, FinancialAccount]
    payments: list[BankLine] = field(default_factory=list)
    files_of: dict[int, list[int]] = field(default_factory=lambda: defaultdict(list))
    missing: list[BankLine] = field(default_factory=list)
    receipts: list[int] = field(default_factory=list)
    unpaid: list[int] = field(default_factory=list)
    statements: list[int] = field(default_factory=list)
    copies: dict[int, int] = field(default_factory=dict)


def _confirmed(db: Session, owner: str, year: int) -> list[int]:
    items = pm.business_items(db, owner, year)
    return [file_id for file_id, rows in items.items() if any(row.status == "confirmed" for row in rows)]


def has_receipts(db: Session, owner: str, year: int) -> bool:
    """Is there a confirmed business receipt in this year?"""
    return bool(_confirmed(db, owner, year))


def _statements(db: Session, owner: str, year: int, business: set[int]) -> list[int]:
    """Statements of the year that report on business accounts only."""
    rows = db.query(FinancialAccountDocument.file_id).filter(
        FinancialAccountDocument.owner_id == owner,
        FinancialAccountDocument.account_id.in_(business),
        FinancialAccountDocument.statement_month >= f"{year:04d}-01",
        FinancialAccountDocument.statement_month <= f"{year:04d}-12",
    )
    mixed = {
        int(row[0])
        for row in db.query(BankLine.file_id)
        .filter(BankLine.owner_id == owner, BankLine.file_id.isnot(None), BankLine.account_id.notin_(business))
        .distinct()
    }
    return [int(row[0]) for row in rows.order_by(FinancialAccountDocument.statement_month) if int(row[0]) not in mixed]


def collect(db: Session, owner: str, year: int) -> Package:
    """Choose the lines, receipts and statements of a year."""
    accounts = {
        int(a.id): a
        for a in db.query(FinancialAccount).filter(
            FinancialAccount.owner_id == owner, FinancialAccount.status != "ignored"
        )
    }
    business = {key for key, account in accounts.items() if account.purpose == pm.BUSINESS}
    package = Package(accounts=accounts, receipts=_confirmed(db, owner, year))
    receipts = set(package.receipts)
    paid = set()
    links = (
        db.query(PaymentLink.line_id, PaymentLink.file_id)
        .join(FileRecord, FileRecord.id == PaymentLink.file_id)
        .filter(PaymentLink.owner_id == owner, PaymentLink.status == pm.LINKED, FileRecord.owner_id == owner)
    )
    for line_id, file_id in links:
        if int(file_id) in receipts:
            package.files_of[int(line_id)].append(int(file_id))
            paid.add(int(file_id))
    linked_lines = {int(row[0]) for row in links}
    own = pm.own_number_hashes(db, owner)
    lines = (
        db.query(BankLine)
        .filter(
            BankLine.owner_id == owner,
            BankLine.booking_date >= dt.date(year, 1, 1),
            BankLine.booking_date < dt.date(year + 1, 1, 1),
            BankLine.account_id.in_(accounts),
        )
        .order_by(BankLine.booking_date, BankLine.id)
    )
    for line in lines:
        line_id = int(line.id)
        if int(line.account_id) not in business and line_id not in package.files_of:
            continue
        package.payments.append(line)
        # A receipt that is linked but not confirmed as business is an open point of the person, not a missing one.
        if (
            int(line.account_id) in business
            and int(line.amount_cents) < 0
            and line_id not in linked_lines
            and not line.no_receipt_needed
            and not pm.is_transfer(line, own)
        ):
            package.missing.append(line)
    package.unpaid = [file_id for file_id in package.receipts if file_id not in paid]
    package.copies = pm.scanned_twice(db, owner, package.receipts)
    package.statements = _statements(db, owner, year, business)
    return package


def _csv(head: list[str], rows: list[list[Any]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(head)
    for row in rows:
        writer.writerow([str(cell) if isinstance(cell, _Amount) else csv_cell(cell) for cell in row])
    return "\ufeff" + out.getvalue()


def _line_row(package: Package, line: BankLine) -> list[Any]:
    value = cast("dt.date | None", line.value_date)
    # The amount is a number and never a formula, so its minus sign must stay a minus sign.
    return [
        f"{line.booking_date:%d.%m.%Y}",
        f"{value:%d.%m.%Y}" if value else "",
        pm.account_name(package.accounts[int(line.account_id)]),
        _Amount(money_text(int(line.amount_cents))),
        line.currency,
        line.counterparty or "",
        " ".join(str(line.reference or "").split()),
    ]


class _Amount(str):
    """A formatted amount; the only cell that may start with a minus sign."""


def _index(package: Package, year: int, names: dict[int, str]) -> bytes:
    """One page: what is in here, sums per account, and the open points."""
    lines = [
        f"Belege und Zahlungen {year}",
        f"Erstellt am {dt.date.today():%d.%m.%Y} mit DocuElevate",
        "",
        "Konten",
    ]
    by_account: dict[int, list[BankLine]] = defaultdict(list)
    for line in package.payments:
        by_account[int(line.account_id)].append(line)
    for account_id, rows in list(by_account.items())[:MAX_ACCOUNTS_ON_INDEX]:
        account = package.accounts[account_id]
        kind = "geschäftlich" if account.purpose == pm.BUSINESS else "privat, nur Zahlungen mit geschäftlichem Beleg"
        lines.append(f"   {pm.account_name(account)} ({kind})".replace("•", "*"))
        currencies = sorted({str(row.currency) for row in rows})
        for currency in currencies:
            own = [int(row.amount_cents) for row in rows if row.currency == currency]
            lines.append(
                f"      {len(own)} Zahlungen, Eingang {money_text(sum(c for c in own if c > 0))} {currency}, "
                f"Ausgang {money_text(sum(c for c in own if c < 0))} {currency}"
            )
    if len(by_account) > MAX_ACCOUNTS_ON_INDEX:
        lines.append(f"   und {len(by_account) - MAX_ACCOUNTS_ON_INDEX} weitere Konten")
    lines += [
        "",
        "Belege",
        f"   {len(package.receipts)} bestätigte geschäftliche Belege, davon {len(names)} als Datei im Ordner "
        f"{RECEIPTS_FOLDER}",
        f"   {len(package.receipts) - len(package.unpaid)} davon einer Zahlung zugeordnet",
        "",
        "Offene Punkte",
        f"   {len(package.missing)} Zahlungen ohne Beleg ({MISSING_CSV})",
        f"   {len(package.unpaid)} Belege ohne Zahlung auf diesen Konten ({UNPAID_CSV})",
        *(
            [f"   {len(package.copies)} Belege sind wohl doppelt vorhanden (Hinweis in {UNPAID_CSV})"]
            if package.copies
            else []
        ),
        "",
        "Dateien",
        f"   {PAYMENTS_CSV}: alle Zahlungen mit dem Namen der Belegdatei",
        f"   {RECEIPTS_FOLDER}/Monat: die Belege, sortiert nach Belegdatum",
        f"   {STATEMENTS_FOLDER}: {len(package.statements)} Kontoauszüge der geschäftlichen Konten",
        "",
        "Zuordnungen beruhen auf festen Regeln oder wurden von Hand bestätigt.",
        "Dies ist eine Vorsortierung und keine Buchführung.",
    ]
    return simple_pdf(lines)


def build(db: Session, export: TaxExport) -> int:
    """Write the ZIP and return how many receipts and payments are in it."""
    owner, year = str(export.owner_id), int(export.tax_year)
    package = collect(db, owner, year)
    views = pm.document_views(db, owner, package.receipts)
    folder = Path(settings.workdir) / "tax_exports"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"package-{export.id}-{secrets.token_hex(8)}.zip"
    export.file_path = str(target)
    used: set[str] = set()
    names: dict[int, str] = {}
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:

        def add(file_id: int, inside: str) -> str:
            record = pm.own_documents(db, owner).filter(FileRecord.id == file_id).first()
            source = source_of(record) if record is not None else None
            if source is None:
                return ""
            name = unique_name(used, inside, sanitize_filename(source.name))
            archive.write(source, name)
            return name

        for file_id in sorted(views, key=lambda key: (views[key]["date"] or "", key)):
            month = (views[file_id]["date"] or "")[:7] or "ohne_Datum"
            if name := add(file_id, f"{RECEIPTS_FOLDER}/{month}"):
                names[file_id] = name
        for file_id in package.statements:
            add(file_id, STATEMENTS_FOLDER)

        def files(line: BankLine) -> str:
            found = [views[f]["title"] if f not in names else names[f] for f in package.files_of[int(line.id)]]
            return ", ".join(found)

        def hint(file_id: int) -> str:
            first = package.copies.get(file_id)
            return f"Wohl doppelt: {names.get(first) or views[first]['title']}" if first in views else ""

        missing = {int(line.id) for line in package.missing}
        archive.writestr(
            PAYMENTS_CSV,
            _csv(
                [*_HEAD, "Beleg", "Stand"],
                [
                    [*_line_row(package, line), files(line) if package.files_of.get(int(line.id)) else "",
                     "Beleg fehlt" if int(line.id) in missing
                     else "zugeordnet" if package.files_of.get(int(line.id)) else ""]
                    for line in package.payments
                ],
            ),
        )  # fmt: skip
        archive.writestr(MISSING_CSV, _csv(_HEAD, [_line_row(package, line) for line in package.missing]))
        archive.writestr(
            UNPAID_CSV,
            _csv(
                ["Belegdatum", "Absender", "Titel", "Betrag EUR", "Datei", "Hinweis"],
                [
                    [views[f]["date"] or "", views[f]["sender"], views[f]["title"],
                     _Amount(money_text(views[f]["amount_cents"])), names.get(f, ""), hint(f)]
                    for f in package.unpaid if f in views
                ],
            ),
        )  # fmt: skip
        archive.writestr(INDEX_PDF, _index(package, year, names))
    return len(package.payments) + len(package.receipts)
