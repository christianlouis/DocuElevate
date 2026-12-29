"""Make a plain XML e-invoice readable and keep PDF plus XML together (#1559).

A plain XRechnung (CII or UBL) has no picture of the invoice.  ``render_invoice_pdf`` draws a simple A4 page from the
values ``parse_invoice`` reads and embeds the original XML as ``xrechnung.xml``.  The rest of the pipeline then treats it
like a hybrid PDF: ``extract_embedded_xml`` finds the XML again and the structured values win over the AI's.

``embed_invoice_xml`` puts a separate XML attachment of a mail into the mail's PDF, so PDF and XML become one document.

Nothing here makes a network call.
"""

from __future__ import annotations

import io
import logging
import os
from pathlib import Path
from typing import Any

from app.utils.einvoice import MAX_XML_BYTES, extract_embedded_xml, parse_invoice, syntax_of
from app.utils.i18n import translate
from app.utils.signed_pdf import is_signed_data

logger = logging.getLogger(__name__)

XML_EXTENSIONS = frozenset({".xml"})
XML_MIME_TYPES = frozenset({"application/xml", "text/xml"})
EMBEDDED_NAME = "xrechnung.xml"
FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
FONT_BOLD = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


def is_xml(filename: str | None, mime_type: str | None = None) -> bool:
    """True when the name or MIME type says XML."""
    extension = os.path.splitext(filename or "")[1].lower()
    mime = (mime_type or "").partition(";")[0].strip().lower()
    return extension in XML_EXTENSIONS or mime in XML_MIME_TYPES


def invoice_xml_from_file(path: str) -> bytes | None:
    """Return the file's bytes when it is an invoice XML, else None.  Never raises."""
    try:
        with open(path, "rb") as stream:
            data = stream.read(MAX_XML_BYTES + 1)
    except OSError:
        return None
    return data if syntax_of(data) else None


def _money(cents: int | None, currency: str | None) -> str:
    if cents is None:
        return ""
    sign = "-" if cents < 0 else ""
    value = abs(cents)
    return f"{sign}{value // 100}.{value % 100:02d} {currency or ''}".strip()


def _rows(invoice: dict[str, Any], locale: str | None) -> list[tuple[str, str]]:
    def label(key: str) -> str:
        return translate(f"einvoice.pdf.{key}", locale)

    period = " – ".join(p for p in (invoice.get("period_start"), invoice.get("period_end")) if p)
    method = invoice.get("payment_method") or "unknown"
    currency = invoice.get("currency")
    rows = [
        (label("number"), invoice.get("number") or ""),
        (label("issue_date"), invoice.get("issue_date") or ""),
        (label("seller"), invoice.get("seller") or ""),
        (label("seller_vat"), invoice.get("seller_vat") or ""),
        (label("buyer"), invoice.get("buyer") or ""),
        (label("period"), period),
        (label("net"), _money(invoice.get("net_cents"), currency)),
        (label("tax"), _money(invoice.get("tax_cents"), currency)),
        (label("gross"), _money(invoice.get("gross_cents"), currency)),
        (label("payable"), _money(invoice.get("payable_cents"), currency)),
        (label("due_date"), invoice.get("due_date") or ""),
        (label("payment_method"), translate(f"einvoice.pdf.method_{method}", locale)),
        (label("iban"), invoice.get("iban") or ""),
    ]
    return [(name, value) for name, value in rows if value]


def _latin1(text: str) -> str:
    """Fallback for systems without DejaVu: the core fonts only know Latin-1."""
    return text.replace("–", "-").replace("€", "EUR").encode("latin-1", "replace").decode("latin-1")


def render_invoice_pdf(xml: bytes, locale: str | None = None) -> bytes | None:
    """Return a readable PDF of an invoice XML with the XML embedded, or None when ``xml`` is not an invoice."""
    invoice = parse_invoice(xml)
    if invoice is None:
        return None
    from fpdf import FPDF

    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    unicode_font = FONT.exists() and FONT_BOLD.exists()
    if unicode_font:
        pdf.add_font("Invoice", fname=str(FONT))
        pdf.add_font("Invoice", style="B", fname=str(FONT_BOLD))
        family = "Invoice"
    else:
        family = "Helvetica"
    clean = (lambda text: text) if unicode_font else _latin1

    title = translate("einvoice.pdf.title", locale, number=invoice.get("number") or "")
    pdf.set_font(family, "B", 16)
    pdf.multi_cell(0, 9, clean(title.strip()), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(family, "", 9)
    pdf.multi_cell(0, 5, clean(translate("einvoice.pdf.note", locale)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    for name, value in _rows(invoice, locale):
        pdf.set_font(family, "B", 10)
        pdf.cell(55, 7, clean(name))
        pdf.set_font(family, "", 10)
        pdf.multi_cell(0, 7, clean(str(value)), new_x="LMARGIN", new_y="NEXT")
    lines = invoice.get("lines") or []
    if lines:
        pdf.ln(3)
        pdf.set_font(family, "B", 11)
        pdf.cell(0, 8, clean(translate("einvoice.pdf.lines", locale)), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(family, "", 10)
        for line in lines:
            pdf.multi_cell(0, 6, clean(f"• {line}" if unicode_font else f"- {line}"), new_x="LMARGIN", new_y="NEXT")
        more = int(invoice.get("line_count") or 0) - len(lines)
        if more > 0:
            pdf.multi_cell(0, 6, clean(translate("einvoice.pdf.more_lines", locale, count=more)))
    return embed_invoice_xml(bytes(pdf.output()), xml)


def embed_invoice_xml(pdf_bytes: bytes, xml: bytes, name: str = EMBEDDED_NAME) -> bytes | None:
    """Return the PDF with ``xml`` attached as ``name``, or None when that fails or the PDF is signed.  Never raises."""
    if is_signed_data(pdf_bytes):
        return None  # attaching a file would break the signature
    try:
        from pypdf import PdfReader, PdfWriter

        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes)))
        writer.add_attachment(name, xml)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except Exception as exc:  # noqa: BLE001 - a damaged PDF keeps its XML as a separate document
        logger.warning("Could not attach the invoice XML to a PDF (%s)", type(exc).__name__)
        return None


def pdf_has_invoice(pdf_bytes: bytes) -> bool:
    """True when the PDF already carries an invoice XML."""
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".pdf") as handle:
        handle.write(pdf_bytes)
        handle.flush()
        return extract_embedded_xml(handle.name) is not None


def pair_mail_parts(parts: list[dict[str, Any]]) -> dict[int, int]:
    """Decide which invoice XML attachment of a mail goes into which PDF attachment.

    ``parts`` holds one dict per attachment with ``index``, ``filename``, ``is_pdf`` and ``invoice`` (True for an
    invoice XML).  Returns ``{xml_index: pdf_index}``.  An XML goes into the PDF with the same base name; failing that,
    into the only PDF of the mail.  With several PDFs and no name match the XML stays a document of its own.
    """
    pdfs = [part for part in parts if part.get("is_pdf")]
    pairs: dict[int, int] = {}
    used: set[int] = set()
    for part in parts:
        if not part.get("invoice"):
            continue
        stem = os.path.splitext(part.get("filename") or "")[0].lower()
        match = next(
            (
                pdf["index"]
                for pdf in pdfs
                if pdf["index"] not in used and os.path.splitext(pdf.get("filename") or "")[0].lower() == stem
            ),
            None,
        )
        if match is None and len(pdfs) == 1 and pdfs[0]["index"] not in used:
            match = pdfs[0]["index"]
        if match is not None:
            pairs[part["index"]] = match
            used.add(match)
    return pairs
