"""Business receipts for DATEV (#1622): a ZIP in the "DATEV XML interface online" layout, version 6.0.

The ZIP holds one ``document.xml`` that lists every receipt, and per receipt its PDF and a ``LedgerImport`` file with
the receipt data (``accountsPayableLedger``: date, amount, currency, invoice number, supplier).  The tax adviser or
the client uploads it unchanged with DATEV's free tool "Belegtransfer" into DATEV Unternehmen online.

DocuElevate does not book: account numbers are left empty, the adviser assigns them.  Only confirmed tax entries
with the purpose ``business`` are exported, never private documents.  Field lengths follow the DATEV limits; longer
values are cut.  No amounts, names or file names are logged.
"""

from __future__ import annotations

import datetime as dt
import json
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from app.models import FileRecord, TaxItem
from app.utils.filename_utils import sanitize_filename
from app.utils.own_invoices import INCOME
from app.utils.paperless_fields import document_date
from app.utils.upcoming import _correspondent

DOCUMENT_NS = "http://xml.datev.de/bedi/tps/document/v06.0"
LEDGER_NS = "http://xml.datev.de/bedi/tps/ledger/v060"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
DOCUMENT_XSD = "Document_v060.xsd"
LEDGER_XSD = "Belegverwaltung_online_ledger_import_v060.xsd"
VERSION = "6.0"
GENERATOR = "DocuElevate"
RECEIPT_TYPE = "Eingangsrechnungen"
PURPOSE = "business"
#: DATEV field limits (characters).
LIMITS = {"invoiceId": 36, "bookingText": 60, "supplierName": 50}
#: VAT rates DATEV accepts without a key of its own; anything else is left out for the adviser.
KNOWN_RATES = (0, 7, 19)


@dataclass
class Receipt:
    """One receipt in the export."""

    item_id: int
    file_id: int
    date: str | None
    amount_cents: int | None
    currency: str
    supplier: str
    invoice_id: str
    title: str
    tax_rate: int | None
    source: Path | None
    problems: list[str] = field(default_factory=list)

    @property
    def exportable(self) -> bool:
        """A receipt needs a date, an amount and its PDF."""
        return not self.problems


def _metadata(record: FileRecord) -> dict[str, Any]:
    try:
        data = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def tax_rate(metadata: dict[str, Any]) -> int | None:
    """The VAT rate in percent from the e-invoice amounts (net and tax), if it is one of 0, 7 or 19."""
    amounts = metadata.get("monetary_amounts")
    if not isinstance(amounts, list):
        return None
    found = {a.get("label"): a.get("amount_cents") for a in amounts if isinstance(a, dict)}
    net, tax = found.get("net"), found.get("tax")
    if not isinstance(net, int) or not isinstance(tax, int) or net <= 0:
        return None
    rate = round(tax * 100 / net)
    return rate if rate in KNOWN_RATES and abs(tax - net * rate / 100) <= 2 else None


def receipts_for(
    rows: list[tuple[TaxItem, FileRecord]],
    year: int,
    person: str,
    month: int | None,
    source_of: Any,
    person_of: Any,
) -> list[Receipt]:
    """The receipts of *person* for *year* (and *month* by document date), confirmed and ``business`` only.

    *source_of* returns the readable PDF of a record or None; *person_of* returns the person key of an item.
    """
    wanted = [
        (i, r)
        for i, r in rows
        if i.tax_year == year and person_of(i) == person and i.status == "confirmed" and i.purpose == PURPOSE
    ]
    result = []
    seen: set[int] = set()
    for item, record in sorted(wanted, key=lambda row: (row[0].id,)):
        if int(record.id) in seen:  # one receipt per document, even with two entries
            continue
        metadata = _metadata(record)
        date = document_date(metadata)
        if month is not None and (not date or date[:7] != f"{year:04d}-{month:02d}"):
            continue
        seen.add(int(record.id))
        einvoice = metadata.get("einvoice") if isinstance(metadata.get("einvoice"), dict) else {}
        receipt = Receipt(
            item_id=int(item.id),
            file_id=int(record.id),
            date=date,
            amount_cents=item.amount_cents,
            currency=_clean(einvoice.get("currency") or "EUR", 3).upper() or "EUR",
            supplier=_clean(_correspondent(record), LIMITS["supplierName"]),
            invoice_id=_clean(metadata.get("reference_number") or einvoice.get("number"), LIMITS["invoiceId"]),
            title=_clean(metadata.get("title") or record.document_title or record.original_filename, 120),
            tax_rate=tax_rate(metadata),
            source=source_of(record),
        )
        if item.category == INCOME:  # the layout below says "incoming invoice", so an own one must not go in
            receipt.problems.append("own_invoice")
        if not date:
            receipt.problems.append("no_date")
        if not receipt.amount_cents:
            receipt.problems.append("no_amount")
        if receipt.source is None:
            receipt.problems.append("no_file")
        result.append(receipt)
    return sorted(result, key=lambda r: (r.date or "", r.file_id))


def preview(receipts: list[Receipt]) -> dict[str, Any]:
    """The dry run: what would be exported and what is left out, and why."""

    def row(r: Receipt) -> dict[str, Any]:
        return {"file_id": r.file_id, "date": r.date, "supplier": r.supplier, "title": r.title,
                "amount_cents": r.amount_cents, "invoice_id": r.invoice_id, "problems": r.problems}  # fmt: skip

    return {
        "count": sum(1 for r in receipts if r.exportable),
        "total_cents": sum(r.amount_cents or 0 for r in receipts if r.exportable),
        "receipts": [row(r) for r in receipts if r.exportable],
        "left_out": [row(r) for r in receipts if not r.exportable],
    }


def _money(cents: int) -> str:
    return f"{cents / 100:.2f}"


def _sub(parent: ET.Element, tag: str, text: str) -> None:
    ET.SubElement(parent, tag).text = text


def ledger_xml(receipt: Receipt) -> bytes:
    """The ``LedgerImport`` file of one receipt.  Element order follows the DATEV schema."""
    ET.register_namespace("", LEDGER_NS)
    ET.register_namespace("xsi", XSI_NS)
    root = ET.Element(
        f"{{{LEDGER_NS}}}LedgerImport",
        {
            f"{{{XSI_NS}}}schemaLocation": f"{LEDGER_NS} {LEDGER_XSD}",
            "version": VERSION,
            "generator_info": GENERATOR,
            "generating_system": GENERATOR,
        },
    )
    amount = _money(int(receipt.amount_cents or 0))
    consolidate = ET.SubElement(
        root,
        f"{{{LEDGER_NS}}}consolidate",
        {
            "consolidatedAmount": amount,
            "consolidatedDate": str(receipt.date),
            "consolidatedCurrencyCode": receipt.currency,
        },  # fmt: skip
    )
    if receipt.invoice_id:
        consolidate.set("consolidatedInvoiceId", receipt.invoice_id)
    ledger = ET.SubElement(consolidate, f"{{{LEDGER_NS}}}accountsPayableLedger")
    _sub(ledger, f"{{{LEDGER_NS}}}date", str(receipt.date))
    _sub(ledger, f"{{{LEDGER_NS}}}amount", amount)
    if receipt.tax_rate is not None:
        _sub(ledger, f"{{{LEDGER_NS}}}tax", f"{receipt.tax_rate:.2f}")
    _sub(ledger, f"{{{LEDGER_NS}}}currencyCode", receipt.currency)
    if receipt.invoice_id:
        _sub(ledger, f"{{{LEDGER_NS}}}invoiceId", receipt.invoice_id)
    text = _clean(" ".join(p for p in (receipt.supplier, receipt.title) if p), LIMITS["bookingText"])
    if text:
        _sub(ledger, f"{{{LEDGER_NS}}}bookingText", text)
    if receipt.supplier:
        _sub(ledger, f"{{{LEDGER_NS}}}supplierName", receipt.supplier)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def document_xml(entries: list[tuple[Receipt, str, str]], now: dt.datetime) -> bytes:
    """``document.xml``: per receipt its data file, its period (key 1) and type (key 3), and its PDF."""
    ET.register_namespace("", DOCUMENT_NS)
    ET.register_namespace("xsi", XSI_NS)
    root = ET.Element(
        f"{{{DOCUMENT_NS}}}archive",
        {
            f"{{{XSI_NS}}}schemaLocation": f"{DOCUMENT_NS} {DOCUMENT_XSD}",
            "version": VERSION,
            "generatingSystem": GENERATOR,
        },  # fmt: skip
    )
    header = ET.SubElement(root, f"{{{DOCUMENT_NS}}}header")
    _sub(header, f"{{{DOCUMENT_NS}}}date", now.replace(microsecond=0, tzinfo=None).isoformat())
    content = ET.SubElement(root, f"{{{DOCUMENT_NS}}}content")
    for receipt, data_name, pdf_name in entries:
        document = ET.SubElement(content, f"{{{DOCUMENT_NS}}}document")
        ledger = ET.SubElement(
            document,
            f"{{{DOCUMENT_NS}}}extension",
            {f"{{{XSI_NS}}}type": "accountsPayableLedger", "datafile": data_name},
        )
        ET.SubElement(ledger, f"{{{DOCUMENT_NS}}}property", {"value": str(receipt.date)[:7], "key": "1"})
        ET.SubElement(ledger, f"{{{DOCUMENT_NS}}}property", {"value": RECEIPT_TYPE, "key": "3"})
        ET.SubElement(document, f"{{{DOCUMENT_NS}}}extension", {f"{{{XSI_NS}}}type": "File", "name": pdf_name})
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def write_zip(receipts: list[Receipt], target: Path, now: dt.datetime | None = None) -> int:
    """Write the ZIP of the exportable receipts to *target*; return how many it holds."""
    now = now or dt.datetime.now(dt.timezone.utc)
    entries: list[tuple[Receipt, str, str]] = []
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for receipt in receipts:
            if not receipt.exportable or receipt.source is None:
                continue
            stem = sanitize_filename(f"Beleg_{receipt.date}_{receipt.file_id}")
            pdf_name, data_name = f"{stem}.pdf", f"{stem}.xml"
            archive.write(receipt.source, pdf_name)
            archive.writestr(data_name, ledger_xml(receipt))
            entries.append((receipt, data_name, pdf_name))
        archive.writestr("document.xml", document_xml(entries, now))
    return len(entries)
