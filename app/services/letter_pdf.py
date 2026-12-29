"""Turn a stored PDF into what a letter service can print: A4 upright pages, with an address sheet in front if wanted.

The same input always gives the same bytes. That lets the sending step check that it prints what the person saw.
"""

import base64
import io
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.utils.einvoice_pdf import FONT
from app.utils.signed_pdf import add_page

logger = logging.getLogger(__name__)

A4_POINTS = (595.276, 841.89)
#: Sheets that fit into one envelope at the Deutsche Post (94 at 80 g).
MAX_SHEETS = 94
MAX_BYTES = 20 * 1024 * 1024
#: Address window of a letter after DIN 5008 (form B), in millimetres: left, top, width, height.
WINDOW_MM = (20.0, 45.0, 90.0, 45.0)
_MM = 72 / 25.4
_TOLERANCE = 3 * _MM
_PREVIEW_DPI = 80


class LetterError(Exception):
    """A letter cannot be prepared or sent. ``key`` names the text ``letters.error_<key>``."""

    def __init__(self, key: str, **params: Any) -> None:
        super().__init__(key)
        self.key = key
        self.params = params


@dataclass(frozen=True)
class Address:
    """Name, second line (optional), street, postcode, town and, for letters abroad, the country."""

    name: str
    street: str
    zip: str
    city: str
    extra: str = ""
    country: str = ""

    def lines(self) -> list[str]:
        """Return the lines as they stand in the address window."""
        lines = [self.name, self.extra, self.street, f"{self.zip} {self.city}".strip(), self.country.upper()]
        return [line for line in lines if line]


def address_field(pdf: Any, sender: Address, recipient: Address) -> None:
    """Write both addresses into the window of the envelope, with the font ``Letter`` of *pdf*."""
    left, width = 25.0, 80.0

    def write(y: float, height: float, size: float, text: str) -> None:
        # A long line gets smaller letters instead of leaving the window.
        pdf.set_font("Letter", size=size)
        needed = pdf.get_string_width(text)
        if needed > width:
            pdf.set_font("Letter", size=max(size * width / needed, 5.5))
        if pdf.get_string_width(text) > width:
            raise LetterError("address_long")
        pdf.set_xy(left, y)
        pdf.cell(width, height, text)

    write(57.0, 4.0, 7, " · ".join(sender.lines()))
    for index, line in enumerate(recipient.lines()):
        write(63.0 + index * 5, 5.0, 10, line)


def _address_sheet(sender: Address, recipient: Address) -> bytes:
    from fpdf import FPDF

    if not FONT.is_file():
        raise LetterError("font")
    pdf = FPDF(unit="mm", format="A4")
    pdf.set_creation_date(datetime(2000, 1, 1, tzinfo=timezone.utc))
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.add_font("Letter", fname=str(FONT))
    pdf.c_margin = 0
    address_field(pdf, sender, recipient)
    return bytes(pdf.output())


def upright_a4(page: Any) -> Any:
    """Return *page* as an upright A4 page. A page of another size is shrunk or enlarged to fit, never cut."""
    from pypdf import PageObject, Transformation

    if page.rotation:
        page.transfer_rotation_to_content()
    box = page.cropbox
    width, height = float(box.width), float(box.height)
    if width <= 0 or height <= 0:
        raise LetterError("pdf")
    same_size = abs(width - A4_POINTS[0]) <= _TOLERANCE and abs(height - A4_POINTS[1]) <= _TOLERANCE
    if same_size and abs(float(box.left)) < 1 and abs(float(box.bottom)) < 1:
        return page
    move = Transformation().translate(-float(box.left), -float(box.bottom))
    if width > height:
        move = move.rotate(90).translate(height, 0)
        width, height = height, width
    scale = min(A4_POINTS[0] / width, A4_POINTS[1] / height)
    move = move.scale(scale).translate((A4_POINTS[0] - width * scale) / 2, (A4_POINTS[1] - height * scale) / 2)
    sheet = PageObject.create_blank_page(width=A4_POINTS[0], height=A4_POINTS[1])
    sheet.merge_transformed_page(page, move)
    return sheet


def build_letter(path: str, sender: Address, recipient: Address, *, cover: bool, duplex: bool) -> tuple[bytes, int]:
    """Return the PDF to print and its number of pages.

    Raises:
        LetterError: The file is locked, broken, too long or too large.
    """
    from pypdf import PdfReader, PdfWriter
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise LetterError("locked")
        writer = PdfWriter()
        count = len(reader.pages)
        if not count:
            raise LetterError("pdf")
        if count > MAX_SHEETS * 2:
            raise LetterError("too_long", sheets=MAX_SHEETS)
        if cover:
            writer.add_page(PdfReader(io.BytesIO(_address_sheet(sender, recipient))).pages[0])
            if duplex:
                writer.add_blank_page(width=A4_POINTS[0], height=A4_POINTS[1])
        for page in reader.pages:
            add_page(writer, upright_a4(page))
        pages = len(writer.pages)
        if sheets(pages, duplex) > MAX_SHEETS:
            raise LetterError("too_long", sheets=MAX_SHEETS)
        buffer = io.BytesIO()
        writer.write(buffer)
    except (PyPdfError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LetterError("pdf") from exc
    if buffer.tell() > MAX_BYTES:
        raise LetterError("too_large", mb=MAX_BYTES // 1024 // 1024)
    return buffer.getvalue(), pages


def sheets(pages: int, duplex: bool) -> int:
    """Return how many sheets of paper *pages* need."""
    return (pages + 1) // 2 if duplex else pages


def first_page_image(pdf: bytes, *, window: bool = True) -> str:
    """Return the first page as a ``data:`` image, with the address window marked if there will be an envelope."""
    from pdf2image import convert_from_bytes
    from pdf2image.exceptions import PDFInfoNotInstalledError
    from PIL import ImageDraw

    try:
        image = convert_from_bytes(pdf, dpi=_PREVIEW_DPI, first_page=1, last_page=1, timeout=30)[0].convert("RGB")
    except PDFInfoNotInstalledError as exc:
        logger.error("Letters need poppler (pdfinfo, pdftoppm) on this server")
        raise LetterError("preview") from exc
    except Exception as exc:  # noqa: BLE001 - poppler reports a broken page in many ways
        raise LetterError("pdf") from exc
    if window:
        left, top, width, height = (round(value / 25.4 * _PREVIEW_DPI) for value in WINDOW_MM)
        ImageDraw.Draw(image).rectangle((left, top, left + width, top + height), outline=(37, 99, 235), width=2)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
