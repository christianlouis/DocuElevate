"""Read e-invoices (#1559): ZUGFeRD 1.0, ZUGFeRD 2.x / Factur-X, XRechnung in CII and UBL.

An e-invoice carries its values as XML, so they are exact and cost no OCR or AI call.  The XML is embedded in a hybrid
PDF (``factur-x.xml``, ``ZUGFeRD-invoice.xml``, ...) or arrives as a plain XML file.  This module finds the XML, checks
that it really is an invoice, and turns it into a small dict of the values DocuElevate stores.

Only ``defusedxml`` parses the XML.  Nothing here makes a network call.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from xml.etree.ElementTree import Element  # noqa: S405 - only used as a type, parsing goes through defusedxml

from defusedxml import ElementTree as SafeET

logger = logging.getLogger(__name__)

# File names under which invoices travel inside a PDF (compared in lower case).
ATTACHMENT_NAMES = {"factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml", "ubl-invoice.xml", "order-x.xml"}
MAX_XML_BYTES = 5 * 1024 * 1024
MAX_LINES = 20

# Root element (local name) -> syntax.  A plain XML file is accepted only when its root is one of these.
ROOTS = {
    "CrossIndustryInvoice": "cii",  # ZUGFeRD 2.x, Factur-X, XRechnung (CII)
    "CrossIndustryDocument": "zugferd1",  # ZUGFeRD 1.0
    "Invoice": "ubl",  # XRechnung (UBL), Peppol BIS
    "CreditNote": "ubl",
}

_TRANSFER = {"1", "20", "30", "31", "42", "58"}
_DEBIT = {"49", "59"}
_CARD = {"48", "54", "55"}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: Element | None, name: str) -> list[Element]:
    if element is None:
        return []
    return [child for child in element if _local(child.tag) == name]


def _find(element: Element | None, *path: str) -> Element | None:
    """Follow ``path`` through direct children by local name and return the first match."""
    for name in path:
        found = _children(element, name)
        if not found:
            return None
        element = found[0]
    return element


def _text(element: Element | None, *path: str) -> str | None:
    node = _find(element, *path)
    value = (node.text or "").strip() if node is not None else ""
    return value or None


def _descendant(element: Element | None, name: str) -> Element | None:
    if element is None:
        return None
    for node in element.iter():
        if _local(node.tag) == name:
            return node
    return None


def _cents(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int((Decimal(value.strip()) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None


def _iso_date(value: str | None) -> str | None:
    """Accept ``20261110`` (format 102), ``2026-11-10`` and date-times; return ``YYYY-MM-DD`` or None."""
    if not value:
        return None
    digits = re.sub(r"[^0-9]", "", value.strip())[:8]
    try:
        return datetime.strptime(digits, "%Y%m%d").date().isoformat() if len(digits) == 8 else None
    except ValueError:
        return None


def payment_method(code: str | None) -> str:
    """Map a UN/CEFACT payment means code to ``transfer``, ``direct_debit``, ``card`` or ``unknown``."""
    if code in _TRANSFER:
        return "transfer"
    if code in _DEBIT:
        return "direct_debit"
    if code in _CARD:
        return "card"
    return "unknown"


def syntax_of(xml: bytes) -> str | None:
    """Return ``cii``, ``zugferd1`` or ``ubl`` when ``xml`` is an invoice, else None.  Never raises."""
    if not xml or len(xml) > MAX_XML_BYTES:
        return None
    try:
        root = SafeET.fromstring(xml)
    except Exception:  # noqa: BLE001 - not XML, or an XML attack that defusedxml refuses
        return None
    name = _local(root.tag)
    syntax = ROOTS.get(name)
    namespace = root.tag[1:].split("}", 1)[0].lower() if root.tag.startswith("{") else ""
    if syntax == "ubl" and "ubl" not in namespace:
        return None
    if syntax in ("cii", "zugferd1") and "crossindustry" not in namespace:
        return None
    return syntax


def extract_embedded_xml(pdf_path: str) -> bytes | None:
    """Return the invoice XML embedded in a PDF, or None.  Never raises."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(pdf_path)
        attachments = reader.attachments
        for name, blobs in attachments.items():
            if str(name).lower() in ATTACHMENT_NAMES:
                for blob in blobs:
                    if syntax_of(blob):
                        return bytes(blob)
        # Some producers use other names: accept any embedded XML that is really an invoice.
        for name, blobs in attachments.items():
            if str(name).lower().endswith(".xml"):
                for blob in blobs:
                    if syntax_of(blob):
                        return bytes(blob)
    except Exception as exc:  # noqa: BLE001 - a damaged PDF must not stop the pipeline
        logger.debug("No embedded invoice in %s (%s)", pdf_path, type(exc).__name__)
    return None


def parse_invoice(xml: bytes) -> dict[str, Any] | None:
    """Return the values of an e-invoice, or None when ``xml`` is not one."""
    syntax = syntax_of(xml)
    if syntax is None:
        return None
    try:
        root = SafeET.fromstring(xml)
        values = {"cii": _parse_cii, "zugferd1": _parse_cii, "ubl": _parse_ubl}[syntax](root, syntax)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read an e-invoice (%s)", type(exc).__name__)
        return None
    values["syntax"] = syntax
    return values


def _parse_cii(root: Element, syntax: str) -> dict[str, Any]:
    old = syntax == "zugferd1"
    header_name = "HeaderExchangedDocument" if old else "ExchangedDocument"
    transaction = "SpecifiedSupplyChainTradeTransaction" if old else "SupplyChainTradeTransaction"
    agreement = "ApplicableSupplyChainTradeAgreement" if old else "ApplicableHeaderTradeAgreement"
    settlement = "ApplicableSupplyChainTradeSettlement" if old else "ApplicableHeaderTradeSettlement"
    summation = (
        "SpecifiedTradeSettlementMonetarySummation" if old else "SpecifiedTradeSettlementHeaderMonetarySummation"
    )
    header = _find(root, header_name)
    trade = _find(root, transaction)
    agree = _find(trade, agreement)
    settle = _find(trade, settlement)
    seller = _find(agree, "SellerTradeParty")
    buyer = _find(agree, "BuyerTradeParty")
    totals = _find(settle, summation)
    means = _find(settle, "SpecifiedTradeSettlementPaymentMeans")
    terms = _find(settle, "SpecifiedTradePaymentTerms")
    vat = None
    for registration in _children(seller, "SpecifiedTaxRegistration"):
        node = _find(registration, "ID")
        if node is not None and node.get("schemeID") == "VA":
            vat = (node.text or "").strip() or None
    period = _find(settle, "BillingSpecifiedPeriod")
    lines = [
        _text(item, "SpecifiedTradeProduct", "Name") or _text(item, "SpecifiedSupplyChainTradeAgreement") or ""
        for item in _children(trade, "IncludedSupplyChainTradeLineItem")
    ]
    iban = _text(means, "PayeePartyCreditorFinancialAccount", "IBANID") or _text(
        means, "PayeePartyCreditorFinancialAccount", "ProprietaryID"
    )
    code = _text(means, "TypeCode")
    guideline = _text(_find(root, "ExchangedDocumentContext"), "GuidelineSpecifiedDocumentContextParameter", "ID")
    if old:
        guideline = _text(
            _find(root, "SpecifiedExchangedDocumentContext"), "GuidelineSpecifiedDocumentContextParameter", "ID"
        )
    due_node = _find(terms, "DueDateDateTime", "DateTimeString") if terms is not None else None
    return {
        "number": _text(header, "ID"),
        "issue_date": _iso_date(_text(header, "IssueDateTime", "DateTimeString")),
        "seller": _text(seller, "Name"),
        "seller_vat": vat,
        "buyer": _text(buyer, "Name"),
        "currency": _text(settle, "InvoiceCurrencyCode"),
        "net_cents": _cents(_text(totals, "TaxBasisTotalAmount")),
        "tax_cents": _cents(_text(totals, "TaxTotalAmount")),
        "gross_cents": _cents(_text(totals, "GrandTotalAmount")),
        "payable_cents": _cents(_text(totals, "DuePayableAmount")),
        "due_date": _iso_date(due_node.text if due_node is not None else None),
        "payment_means_code": code,
        "payment_method": payment_method(code),
        "iban": re.sub(r"\s+", "", iban).upper() if iban else None,
        "period_start": _iso_date(_text(period, "StartDateTime", "DateTimeString")),
        "period_end": _iso_date(_text(period, "EndDateTime", "DateTimeString")),
        "profile": guideline,
        "line_count": len(lines),
        "lines": [line for line in lines if line][:MAX_LINES],
    }


def _parse_ubl(root: Element, _syntax: str) -> dict[str, Any]:
    credit = _local(root.tag) == "CreditNote"
    line_name = "CreditNoteLine" if credit else "InvoiceLine"
    seller = _find(root, "AccountingSupplierParty", "Party")
    buyer = _find(root, "AccountingCustomerParty", "Party")
    totals = _find(root, "LegalMonetaryTotal")
    means = _find(root, "PaymentMeans")
    period = _find(root, "InvoicePeriod")
    lines = [
        _text(item, "Item", "Name") or _text(item, "Item", "Description") or "" for item in _children(root, line_name)
    ]
    code = _text(means, "PaymentMeansCode")
    iban = _text(means, "PayeeFinancialAccount", "ID")

    def party_name(party: Element | None) -> str | None:
        return _text(party, "PartyLegalEntity", "RegistrationName") or _text(party, "PartyName", "Name")

    return {
        "number": _text(root, "ID"),
        "issue_date": _iso_date(_text(root, "IssueDate")),
        "seller": party_name(seller),
        "seller_vat": _text(seller, "PartyTaxScheme", "CompanyID"),
        "buyer": party_name(buyer),
        "currency": _text(root, "DocumentCurrencyCode"),
        "net_cents": _cents(_text(totals, "TaxExclusiveAmount")),
        "tax_cents": _cents(_text(_find(root, "TaxTotal"), "TaxAmount")),
        "gross_cents": _cents(_text(totals, "TaxInclusiveAmount")),
        "payable_cents": _cents(_text(totals, "PayableAmount")),
        "due_date": _iso_date(_text(root, "DueDate") or _text(root, "PaymentMeans", "PaymentDueDate")),
        "payment_means_code": code,
        "payment_method": payment_method(code),
        "iban": re.sub(r"\s+", "", iban).upper() if iban else None,
        "period_start": _iso_date(_text(period, "StartDate")),
        "period_end": _iso_date(_text(period, "EndDate")),
        "profile": _text(root, "CustomizationID"),
        "line_count": len(lines),
        "lines": [line for line in lines if line][:MAX_LINES],
    }


def safe_filename_part(text: str | None, limit: int = 40) -> str:
    """Reduce a seller or title to letters and digits joined by underscores, for the suggested file name."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", (text or "").strip()).strip("_")
    return cleaned[:limit].strip("_")


def apply_to_metadata(invoice: dict[str, Any], metadata: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Overlay the structured values on the AI metadata and return the facts to store, or None to keep the AI's facts.

    Structured values win over the AI's.  The AI keeps what the XML does not carry: title, tags, language.
    """
    seller = invoice.get("seller")
    if seller:
        metadata["absender"] = seller
        metadata["correspondent"] = seller
    if invoice.get("buyer"):
        metadata["empfaenger"] = invoice["buyer"]
    metadata["kommunikationsart"] = "Rechnung"
    metadata["kommunikationskategorie"] = "Finanz_und_Vertragsdokumente"
    metadata["document_type"] = "Invoice"
    if invoice.get("number"):
        metadata["reference_number"] = invoice["number"]
    amounts = [
        {"label": label, "amount_cents": invoice[key], "currency": invoice.get("currency")}
        for label, key in (
            ("net", "net_cents"),
            ("tax", "tax_cents"),
            ("gross", "gross_cents"),
            ("payable", "payable_cents"),
        )
        if invoice.get(key) is not None
    ]
    if amounts:
        metadata["monetary_amounts"] = amounts
    issued = invoice.get("issue_date")
    if issued:
        parts = [issued, safe_filename_part(seller, 30), safe_filename_part(invoice.get("number"), 20)]
        metadata["filename"] = "_".join(p for p in parts if p) + "_Rechnung"
    metadata["einvoice"] = {
        key: invoice.get(key)
        for key in (
            "syntax",
            "profile",
            "number",
            "issue_date",
            "due_date",
            "seller_vat",
            "currency",
            "payment_method",
            "iban",
            "period_start",
            "period_end",
            "line_count",
        )
    }
    method = invoice.get("payment_method")
    if method in ("direct_debit", "card"):
        return []  # collected by the seller: nothing for the reader to pay
    due = invoice.get("due_date")
    amount = invoice.get("payable_cents") if invoice.get("payable_cents") is not None else invoice.get("gross_cents")
    if method == "transfer" and due and amount and amount > 0:
        number = invoice.get("number") or ""
        return [
            {
                "kind": "payment_due",
                "due_date": due,
                "amount_cents": amount,
                "currency": invoice.get("currency") or "EUR",
                "payee": seller,
                "iban": invoice.get("iban"),
                "payment_reference": number or None,
                "label": f"Rechnung {number}".strip(),
                "evidence": "E-Rechnung (strukturierte Daten)",
                "confidence": 100,
            }
        ]
    return None
