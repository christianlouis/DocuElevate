"""E-invoices (#1559): detect and read ZUGFeRD 1, ZUGFeRD 2 / Factur-X, XRechnung CII and UBL.  Artificial data only."""

import io
import os

import pytest
from pypdf import PdfWriter

from app.utils import einvoice as ei

CII = """<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
  xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
  xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100">
 <rsm:ExchangedDocumentContext><ram:GuidelineSpecifiedDocumentContextParameter>
   <ram:ID>urn:cen.eu:en16931:2017</ram:ID></ram:GuidelineSpecifiedDocumentContextParameter></rsm:ExchangedDocumentContext>
 <rsm:ExchangedDocument><ram:ID>RE-2026-0042</ram:ID><ram:TypeCode>380</ram:TypeCode>
  <ram:IssueDateTime><udt:DateTimeString format="102">20261105</udt:DateTimeString></ram:IssueDateTime></rsm:ExchangedDocument>
 <rsm:SupplyChainTradeTransaction>
  <ram:IncludedSupplyChainTradeLineItem><ram:SpecifiedTradeProduct><ram:Name>Server Hosting</ram:Name></ram:SpecifiedTradeProduct></ram:IncludedSupplyChainTradeLineItem>
  <ram:IncludedSupplyChainTradeLineItem><ram:SpecifiedTradeProduct><ram:Name>Backup</ram:Name></ram:SpecifiedTradeProduct></ram:IncludedSupplyChainTradeLineItem>
  <ram:ApplicableHeaderTradeAgreement>
   <ram:SellerTradeParty><ram:Name>Beispiel Hosting GmbH</ram:Name>
     <ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">DE123456789</ram:ID></ram:SpecifiedTaxRegistration></ram:SellerTradeParty>
   <ram:BuyerTradeParty><ram:Name>Erika Musterfrau</ram:Name></ram:BuyerTradeParty>
  </ram:ApplicableHeaderTradeAgreement>
  <ram:ApplicableHeaderTradeSettlement>
   <ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>
   <ram:SpecifiedTradeSettlementPaymentMeans><ram:TypeCode>58</ram:TypeCode>
     <ram:PayeePartyCreditorFinancialAccount><ram:IBANID>DE89 3704 0044 0532 0130 00</ram:IBANID></ram:PayeePartyCreditorFinancialAccount>
   </ram:SpecifiedTradeSettlementPaymentMeans>
   <ram:BillingSpecifiedPeriod><ram:StartDateTime><udt:DateTimeString format="102">20261001</udt:DateTimeString></ram:StartDateTime>
     <ram:EndDateTime><udt:DateTimeString format="102">20261031</udt:DateTimeString></ram:EndDateTime></ram:BillingSpecifiedPeriod>
   <ram:SpecifiedTradePaymentTerms><ram:DueDateDateTime><udt:DateTimeString format="102">20261119</udt:DateTimeString></ram:DueDateDateTime></ram:SpecifiedTradePaymentTerms>
   <ram:SpecifiedTradeSettlementHeaderMonetarySummation>
     <ram:TaxBasisTotalAmount>100.00</ram:TaxBasisTotalAmount><ram:TaxTotalAmount currencyID="EUR">19.00</ram:TaxTotalAmount>
     <ram:GrandTotalAmount>119.00</ram:GrandTotalAmount><ram:DuePayableAmount>119.00</ram:DuePayableAmount>
   </ram:SpecifiedTradeSettlementHeaderMonetarySummation>
  </ram:ApplicableHeaderTradeSettlement>
 </rsm:SupplyChainTradeTransaction>
</rsm:CrossIndustryInvoice>"""

ZUGFERD1 = """<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossIndustryDocument xmlns:rsm="urn:ferd:CrossIndustryDocument:invoice:1p0"
  xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:12"
  xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:15">
 <rsm:HeaderExchangedDocument><ram:ID>2026-77</ram:ID>
  <ram:IssueDateTime><udt:DateTimeString format="102">20261201</udt:DateTimeString></ram:IssueDateTime></rsm:HeaderExchangedDocument>
 <rsm:SpecifiedSupplyChainTradeTransaction>
  <ram:ApplicableSupplyChainTradeAgreement>
   <ram:SellerTradeParty><ram:Name>Schreinerei Beispiel</ram:Name></ram:SellerTradeParty>
   <ram:BuyerTradeParty><ram:Name>Max Mustermann</ram:Name></ram:BuyerTradeParty>
  </ram:ApplicableSupplyChainTradeAgreement>
  <ram:ApplicableSupplyChainTradeSettlement>
   <ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>
   <ram:SpecifiedTradeSettlementPaymentMeans><ram:TypeCode>31</ram:TypeCode></ram:SpecifiedTradeSettlementPaymentMeans>
   <ram:SpecifiedTradePaymentTerms><ram:DueDateDateTime><udt:DateTimeString format="102">20261215</udt:DateTimeString></ram:DueDateDateTime></ram:SpecifiedTradePaymentTerms>
   <ram:SpecifiedTradeSettlementMonetarySummation>
     <ram:TaxBasisTotalAmount>840.34</ram:TaxBasisTotalAmount><ram:TaxTotalAmount>159.66</ram:TaxTotalAmount>
     <ram:GrandTotalAmount>1000.00</ram:GrandTotalAmount><ram:DuePayableAmount>1000.00</ram:DuePayableAmount>
   </ram:SpecifiedTradeSettlementMonetarySummation>
  </ram:ApplicableSupplyChainTradeSettlement>
 </rsm:SpecifiedSupplyChainTradeTransaction>
</rsm:CrossIndustryDocument>"""

UBL = """<?xml version="1.0" encoding="UTF-8"?>
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
  xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
  xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
 <cbc:CustomizationID>urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0</cbc:CustomizationID>
 <cbc:ID>X-1001</cbc:ID><cbc:IssueDate>2026-11-20</cbc:IssueDate><cbc:DueDate>2026-12-20</cbc:DueDate>
 <cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>
 <cac:InvoicePeriod><cbc:StartDate>2026-11-01</cbc:StartDate><cbc:EndDate>2026-11-30</cbc:EndDate></cac:InvoicePeriod>
 <cac:AccountingSupplierParty><cac:Party><cac:PartyLegalEntity><cbc:RegistrationName>Stadt Beispielstadt</cbc:RegistrationName></cac:PartyLegalEntity>
   <cac:PartyTaxScheme><cbc:CompanyID>DE999999999</cbc:CompanyID></cac:PartyTaxScheme></cac:Party></cac:AccountingSupplierParty>
 <cac:AccountingCustomerParty><cac:Party><cac:PartyName><cbc:Name>Erika Musterfrau</cbc:Name></cac:PartyName></cac:Party></cac:AccountingCustomerParty>
 <cac:PaymentMeans><cbc:PaymentMeansCode>59</cbc:PaymentMeansCode></cac:PaymentMeans>
 <cac:TaxTotal><cbc:TaxAmount currencyID="EUR">0.00</cbc:TaxAmount></cac:TaxTotal>
 <cac:LegalMonetaryTotal><cbc:TaxExclusiveAmount>50.00</cbc:TaxExclusiveAmount><cbc:TaxInclusiveAmount>50.00</cbc:TaxInclusiveAmount>
   <cbc:PayableAmount>50.00</cbc:PayableAmount></cac:LegalMonetaryTotal>
 <cac:InvoiceLine><cac:Item><cbc:Name>Gebühr</cbc:Name></cac:Item></cac:InvoiceLine>
</Invoice>"""


def _pdf_with(tmp_path, name: str, xml: str | None) -> str:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if xml is not None:
        writer.add_attachment(name, xml.encode())
    path = os.path.join(tmp_path, "inv.pdf")
    buffer = io.BytesIO()
    writer.write(buffer)
    with open(path, "wb") as handle:
        handle.write(buffer.getvalue())
    return path


def test_cii_factur_x_values_are_read_exactly() -> None:
    inv = ei.parse_invoice(CII.encode())
    assert inv is not None
    assert inv["syntax"] == "cii" and inv["profile"] == "urn:cen.eu:en16931:2017"
    assert (inv["number"], inv["issue_date"], inv["due_date"]) == ("RE-2026-0042", "2026-11-05", "2026-11-19")
    assert (inv["seller"], inv["seller_vat"], inv["buyer"]) == (
        "Beispiel Hosting GmbH",
        "DE123456789",
        "Erika Musterfrau",
    )
    assert (inv["net_cents"], inv["tax_cents"], inv["gross_cents"], inv["payable_cents"]) == (10000, 1900, 11900, 11900)
    assert inv["iban"] == "DE89370400440532013000" and inv["payment_method"] == "transfer"
    assert (inv["period_start"], inv["period_end"]) == ("2026-10-01", "2026-10-31")
    assert inv["line_count"] == 2 and inv["lines"] == ["Server Hosting", "Backup"]


def test_zugferd_1_is_read() -> None:
    inv = ei.parse_invoice(ZUGFERD1.encode())
    assert inv is not None and inv["syntax"] == "zugferd1"
    assert (inv["number"], inv["seller"], inv["gross_cents"], inv["due_date"]) == (
        "2026-77",
        "Schreinerei Beispiel",
        100000,
        "2026-12-15",
    )
    assert inv["payment_method"] == "transfer"


def test_ubl_xrechnung_is_read_and_direct_debit_is_recognised() -> None:
    inv = ei.parse_invoice(UBL.encode())
    assert inv is not None and inv["syntax"] == "ubl"
    assert (inv["number"], inv["seller"], inv["seller_vat"], inv["buyer"]) == (
        "X-1001",
        "Stadt Beispielstadt",
        "DE999999999",
        "Erika Musterfrau",
    )
    assert inv["payment_method"] == "direct_debit" and inv["payable_cents"] == 5000


@pytest.mark.parametrize(
    "xml",
    [
        b"<html><body>not an invoice</body></html>",
        b"<Invoice><ID>1</ID></Invoice>",  # right name, no UBL namespace
        b"not xml at all",
        b"",
        b'<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]><Invoice xmlns="urn:oasis:ubl">&b;</Invoice>',
    ],
)
def test_other_xml_is_not_an_invoice(xml: bytes) -> None:
    assert ei.syntax_of(xml) is None and ei.parse_invoice(xml) is None


def test_embedded_xml_is_found_in_a_hybrid_pdf(tmp_path) -> None:
    for name, xml in (("factur-x.xml", CII), ("ZUGFeRD-invoice.xml", ZUGFERD1), ("anything.xml", UBL)):
        pdf = _pdf_with(tmp_path, name, xml)
        found = ei.extract_embedded_xml(pdf)
        assert found is not None and ei.parse_invoice(found) is not None
    assert ei.extract_embedded_xml(_pdf_with(tmp_path, "x.xml", "<a/>")) is None
    assert ei.extract_embedded_xml(_pdf_with(tmp_path, "x.xml", None)) is None
    assert ei.extract_embedded_xml(os.path.join(tmp_path, "missing.pdf")) is None


def test_structured_values_win_and_facts_follow_the_payment_method() -> None:
    meta = {"absender": "KI Name", "empfaenger": "Unknown", "title": "Rechnung November", "filename": "2023-10-01_x"}
    facts = ei.apply_to_metadata(ei.parse_invoice(CII.encode()) or {}, meta)
    assert meta["absender"] == "Beispiel Hosting GmbH" and meta["empfaenger"] == "Erika Musterfrau"
    assert meta["title"] == "Rechnung November"  # the AI keeps what the XML does not carry
    assert meta["filename"] == "2026-11-05_Beispiel_Hosting_GmbH_RE_2026_0042_Rechnung"
    assert meta["reference_number"] == "RE-2026-0042" and meta["einvoice"]["syntax"] == "cii"
    assert facts and facts[0]["kind"] == "payment_due" and facts[0]["amount_cents"] == 11900
    assert facts[0]["due_date"] == "2026-11-19" and facts[0]["iban"] == "DE89370400440532013000"
    assert ei.apply_to_metadata(ei.parse_invoice(UBL.encode()) or {}, {}) == []  # direct debit: nothing to pay


def test_metadata_task_overlays_the_invoice(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.tasks import extract_metadata_with_gpt as task

    pdf = _pdf_with(tmp_path, "factur-x.xml", CII)
    meta = {"absender": "KI"}
    facts = task._apply_einvoice(None, pdf, meta, [{"kind": "payment_due"}])
    assert meta["absender"] == "Beispiel Hosting GmbH"
    assert isinstance(facts, list) and facts[0]["evidence"].startswith("E-Rechnung")
    plain = {"absender": "KI"}
    assert task._apply_einvoice(None, "/does/not/exist.pdf", plain, "keep") == "keep" and plain["absender"] == "KI"
