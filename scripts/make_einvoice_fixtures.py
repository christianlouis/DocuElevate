#!/usr/bin/env python3
"""Generate the e-invoice test files in ``tests/fixtures/einvoice/`` (#1559).

Every company, person, address, IBAN and amount below is invented.  The IBANs are the published example IBANs
(DE89 3704 0044 0532 0130 00 and similar) that belong to no real account.  Never add a real invoice here: the
repository is public.

Run from the repository root:  ``python scripts/make_einvoice_fixtures.py``
The output is deterministic, so re-running it on an unchanged script leaves ``git status`` clean.
"""

from __future__ import annotations

import io
import sys
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

from fpdf import FPDF
from pypdf import PdfReader, PdfWriter

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "einvoice"
FIXED = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

CII_NS = (
    'xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100" '
    'xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100" '
    'xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"'
)


def _date(value: str) -> str:
    return f'<udt:DateTimeString format="102">{value}</udt:DateTimeString>'


def cii(
    *,
    number: str,
    guideline: str,
    seller: str,
    vat: str,
    buyer: str,
    issued: str,
    due: str | None,
    means: str,
    payee_account: str | None,
    net: str,
    tax: str,
    gross: str,
    lines: list[str],
) -> bytes:
    """A Factur-X / ZUGFeRD 2.x / XRechnung CII invoice."""
    items = "".join(
        "<ram:IncludedSupplyChainTradeLineItem><ram:SpecifiedTradeProduct>"
        f"<ram:Name>{name}</ram:Name></ram:SpecifiedTradeProduct></ram:IncludedSupplyChainTradeLineItem>"
        for name in lines
    )
    account = (
        f"<ram:PayeePartyCreditorFinancialAccount><ram:IBANID>{payee_account}</ram:IBANID>"
        "</ram:PayeePartyCreditorFinancialAccount>"
        if payee_account
        else ""
    )
    terms = (
        f"<ram:SpecifiedTradePaymentTerms><ram:DueDateDateTime>{_date(due)}</ram:DueDateDateTime>"
        "</ram:SpecifiedTradePaymentTerms>"
        if due
        else ""
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossIndustryInvoice {CII_NS}>
 <rsm:ExchangedDocumentContext><ram:GuidelineSpecifiedDocumentContextParameter><ram:ID>{guideline}</ram:ID>
 </ram:GuidelineSpecifiedDocumentContextParameter></rsm:ExchangedDocumentContext>
 <rsm:ExchangedDocument><ram:ID>{number}</ram:ID><ram:TypeCode>380</ram:TypeCode>
  <ram:IssueDateTime>{_date(issued)}</ram:IssueDateTime></rsm:ExchangedDocument>
 <rsm:SupplyChainTradeTransaction>{items}
  <ram:ApplicableHeaderTradeAgreement>
   <ram:SellerTradeParty><ram:Name>{seller}</ram:Name>
    <ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">{vat}</ram:ID></ram:SpecifiedTaxRegistration></ram:SellerTradeParty>
   <ram:BuyerTradeParty><ram:Name>{buyer}</ram:Name></ram:BuyerTradeParty>
  </ram:ApplicableHeaderTradeAgreement>
  <ram:ApplicableHeaderTradeSettlement>
   <ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>
   <ram:SpecifiedTradeSettlementPaymentMeans><ram:TypeCode>{means}</ram:TypeCode>{account}
   </ram:SpecifiedTradeSettlementPaymentMeans>{terms}
   <ram:SpecifiedTradeSettlementHeaderMonetarySummation>
    <ram:TaxBasisTotalAmount>{net}</ram:TaxBasisTotalAmount><ram:TaxTotalAmount currencyID="EUR">{tax}</ram:TaxTotalAmount>
    <ram:GrandTotalAmount>{gross}</ram:GrandTotalAmount><ram:DuePayableAmount>{gross}</ram:DuePayableAmount>
   </ram:SpecifiedTradeSettlementHeaderMonetarySummation>
  </ram:ApplicableHeaderTradeSettlement>
 </rsm:SupplyChainTradeTransaction>
</rsm:CrossIndustryInvoice>
""".encode()


ZUGFERD1 = """<?xml version="1.0" encoding="UTF-8"?>
<rsm:CrossIndustryDocument xmlns:rsm="urn:ferd:CrossIndustryDocument:invoice:1p0"
  xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:12"
  xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:15">
 <rsm:SpecifiedExchangedDocumentContext><ram:GuidelineSpecifiedDocumentContextParameter>
  <ram:ID>urn:ferd:CrossIndustryDocument:invoice:1p0:extended</ram:ID>
 </ram:GuidelineSpecifiedDocumentContextParameter></rsm:SpecifiedExchangedDocumentContext>
 <rsm:HeaderExchangedDocument><ram:ID>2026-0815</ram:ID>
  <ram:IssueDateTime><udt:DateTimeString format="102">20261201</udt:DateTimeString></ram:IssueDateTime>
 </rsm:HeaderExchangedDocument>
 <rsm:SpecifiedSupplyChainTradeTransaction>
  <ram:ApplicableSupplyChainTradeAgreement>
   <ram:SellerTradeParty><ram:Name>Tischlerei Holzwurm Beispiel</ram:Name>
    <ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">DE000000001</ram:ID></ram:SpecifiedTaxRegistration>
   </ram:SellerTradeParty>
   <ram:BuyerTradeParty><ram:Name>Max Mustermann</ram:Name></ram:BuyerTradeParty>
  </ram:ApplicableSupplyChainTradeAgreement>
  <ram:ApplicableSupplyChainTradeSettlement>
   <ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>
   <ram:SpecifiedTradeSettlementPaymentMeans><ram:TypeCode>31</ram:TypeCode>
    <ram:PayeePartyCreditorFinancialAccount><ram:IBANID>DE02120300000000202051</ram:IBANID>
    </ram:PayeePartyCreditorFinancialAccount>
   </ram:SpecifiedTradeSettlementPaymentMeans>
   <ram:SpecifiedTradePaymentTerms><ram:DueDateDateTime>
    <udt:DateTimeString format="102">20261215</udt:DateTimeString></ram:DueDateDateTime></ram:SpecifiedTradePaymentTerms>
   <ram:SpecifiedTradeSettlementMonetarySummation>
    <ram:TaxBasisTotalAmount>840.34</ram:TaxBasisTotalAmount><ram:TaxTotalAmount>159.66</ram:TaxTotalAmount>
    <ram:GrandTotalAmount>1000.00</ram:GrandTotalAmount><ram:DuePayableAmount>1000.00</ram:DuePayableAmount>
   </ram:SpecifiedTradeSettlementMonetarySummation>
  </ram:ApplicableSupplyChainTradeSettlement>
  <ram:IncludedSupplyChainTradeLineItem><ram:SpecifiedTradeProduct><ram:Name>Einbauschrank Eiche</ram:Name>
  </ram:SpecifiedTradeProduct></ram:IncludedSupplyChainTradeLineItem>
 </rsm:SpecifiedSupplyChainTradeTransaction>
</rsm:CrossIndustryDocument>
""".encode()

UBL_DEBIT = """<?xml version="1.0" encoding="UTF-8"?>
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
  xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
  xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
 <cbc:CustomizationID>urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0</cbc:CustomizationID>
 <cbc:ID>GEB-2026-4711</cbc:ID><cbc:IssueDate>2026-11-20</cbc:IssueDate><cbc:DueDate>2026-12-20</cbc:DueDate>
 <cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>
 <cac:InvoicePeriod><cbc:StartDate>2026-11-01</cbc:StartDate><cbc:EndDate>2026-11-30</cbc:EndDate></cac:InvoicePeriod>
 <cac:AccountingSupplierParty><cac:Party>
  <cac:PartyLegalEntity><cbc:RegistrationName>Stadtwerke Musterstadt Beispiel</cbc:RegistrationName></cac:PartyLegalEntity>
  <cac:PartyTaxScheme><cbc:CompanyID>DE000000002</cbc:CompanyID></cac:PartyTaxScheme>
 </cac:Party></cac:AccountingSupplierParty>
 <cac:AccountingCustomerParty><cac:Party><cac:PartyName><cbc:Name>Erika Musterfrau</cbc:Name></cac:PartyName>
 </cac:Party></cac:AccountingCustomerParty>
 <cac:PaymentMeans><cbc:PaymentMeansCode>59</cbc:PaymentMeansCode></cac:PaymentMeans>
 <cac:TaxTotal><cbc:TaxAmount currencyID="EUR">7.98</cbc:TaxAmount></cac:TaxTotal>
 <cac:LegalMonetaryTotal><cbc:TaxExclusiveAmount currencyID="EUR">42.00</cbc:TaxExclusiveAmount>
  <cbc:TaxInclusiveAmount currencyID="EUR">49.98</cbc:TaxInclusiveAmount>
  <cbc:PayableAmount currencyID="EUR">49.98</cbc:PayableAmount></cac:LegalMonetaryTotal>
 <cac:InvoiceLine><cbc:ID>1</cbc:ID><cac:Item><cbc:Name>Abschlag Wasser November</cbc:Name></cac:Item></cac:InvoiceLine>
</Invoice>
""".encode()

DMARC = b"""<?xml version="1.0" encoding="UTF-8"?>
<feedback>
 <report_metadata><org_name>mail.example</org_name><report_id>0000000001</report_id>
  <date_range><begin>1764547200</begin><end>1764633599</end></date_range></report_metadata>
 <policy_published><domain>example.org</domain><p>none</p></policy_published>
 <record><row><source_ip>192.0.2.1</source_ip><count>1</count></row></record>
</feedback>
"""


def plain_pdf(lines: list[str]) -> bytes:
    """A small text PDF with a fixed creation date, so the output is the same on every run."""
    pdf = FPDF(format="A4")
    pdf.set_creation_date(FIXED)
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    for line in lines:
        pdf.cell(0, 8, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def hybrid(pdf: bytes, name: str, xml: bytes) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf)))
    writer.add_attachment(name, xml)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def mail_with_pdf_and_xml(pdf: bytes, xml: bytes) -> bytes:
    message = EmailMessage()
    message["From"] = "rechnung@hosting.example"
    message["To"] = "post@familie.example"
    message["Subject"] = "Ihre Rechnung RE-2026-0100"
    message["Date"] = format_datetime(FIXED)
    message["Message-ID"] = "<einvoice-fixture-1@hosting.example>"
    message.set_content("Anbei Ihre Rechnung als PDF und als XRechnung.\n")
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename="RE-2026-0100.pdf")
    message.add_attachment(xml, maintype="application", subtype="xml", filename="RE-2026-0100.xml")
    message.set_boundary("einvoice-fixture-boundary")  # fixed, so the file is the same on every run
    return bytes(message)


def build() -> dict[str, bytes]:
    """Return file name -> content for every fixture."""
    en16931 = cii(
        number="RE-2026-0042",
        guideline="urn:cen.eu:en16931:2017",
        seller="Beispiel Hosting GmbH",
        vat="DE000000003",
        buyer="Erika Musterfrau",
        issued="20261105",
        due="20261119",
        means="58",
        payee_account="DE89370400440532013000",
        net="100.00",
        tax="19.00",
        gross="119.00",
        lines=[f"Server Beispiel {n}" for n in range(1, 26)],
    )
    xrechnung_profile = cii(
        number="NC-2026-777",
        guideline="urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0",
        seller="Netz Beispiel eG",
        vat="DE000000004",
        buyer="Max Mustermann",
        issued="20261110",
        due="20261124",
        means="58",
        payee_account="DE75512108001245126199",
        net="10.00",
        tax="1.90",
        gross="11.90",
        lines=["Webhosting Beispiel"],
    )
    minimum = cii(
        number="MIN-1",
        guideline="urn:factur-x.eu:1p0:minimum",
        seller="Kiosk Beispiel",
        vat="DE000000005",
        buyer="Max Mustermann",
        issued="20261111",
        due=None,
        means="10",
        payee_account=None,
        net="8.40",
        tax="1.60",
        gross="10.00",
        lines=[],
    )
    transfer_cii = cii(
        number="XR-2026-0007",
        guideline="urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0",
        seller="Ingenieurbüro Muster Beispiel",
        vat="DE000000006",
        buyer="Erika Musterfrau",
        issued="20261201",
        due="20261231",
        means="58",
        payee_account="DE89370400440532013000",
        net="500.00",
        tax="95.00",
        gross="595.00",
        lines=["Beratung Dezember", "Reisekosten"],
    )
    mail_xml = cii(
        number="RE-2026-0100",
        guideline="urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0",
        seller="Beispiel Hosting GmbH",
        vat="DE000000003",
        buyer="Erika Musterfrau",
        issued="20261201",
        due="20261215",
        means="58",
        payee_account="DE89370400440532013000",
        net="20.00",
        tax="3.80",
        gross="23.80",
        lines=["Server Beispiel"],
    )
    return {
        "zugferd1_extended.pdf": hybrid(
            plain_pdf(["Rechnung 2026-0815", "Tischlerei"]), "ZUGFeRD-invoice.xml", ZUGFERD1
        ),
        "facturx_en16931.pdf": hybrid(plain_pdf(["Rechnung RE-2026-0042"]), "factur-x.xml", en16931),
        "facturx_xrechnung.pdf": hybrid(plain_pdf(["Rechnung NC-2026-777"]), "factur-x.xml", xrechnung_profile),
        "facturx_minimum.pdf": hybrid(plain_pdf(["Rechnung MIN-1"]), "factur-x.xml", minimum),
        "xrechnung_cii_transfer.xml": transfer_cii,
        "xrechnung_ubl_debit.xml": UBL_DEBIT,
        "mail_pdf_and_xml.eml": mail_with_pdf_and_xml(plain_pdf(["Rechnung RE-2026-0100"]), mail_xml),
        "plain_letter.pdf": plain_pdf(["Ein ganz normaler Brief ohne E-Rechnung."]),
        "dmarc_report.xml": DMARC,
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, content in build().items():
        (OUT / name).write_bytes(content)
        print(f"wrote {OUT / name} ({len(content)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
