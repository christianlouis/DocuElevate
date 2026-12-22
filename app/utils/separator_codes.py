"""Separator sheets with a QR code (#1484).

A user prints separator sheets from their account, puts one between the
documents of a paper stack and scans the stack in one go. The split check finds
the sheets by their QR code, so detection does not depend on OCR quality. The
printed word ``TRENNBLATT`` stays on the sheet as a fallback for the text check.

The QR payload is ``DE-SEP:1:<sheet_id>``. It holds no user id, URL or other
personal data; the version number lets the format change later.
"""

from __future__ import annotations

import io
import logging
import re
import secrets
import shutil
import time
from typing import TYPE_CHECKING, Any

from app.config import settings
from app.utils.tribe_colors import TRIBE_COLORS

if TYPE_CHECKING:
    from PIL import Image

logger = logging.getLogger(__name__)

PAYLOAD_PREFIX = "DE-SEP:"
PAYLOAD_VERSION = "1"
MIN_SHEETS = 1
MAX_SHEETS = 100
DEFAULT_SHEETS = 20

# A4 at 150 dpi: crisp enough to print, small enough to send.
_DPI = 150
_PAGE_SIZE = (1240, 1754)
_QR_MIN_MM = 70
_DETECT_DPI = 120


def new_sheet_id() -> str:
    """Return a random 12-character URL-safe sheet id."""
    return secrets.token_urlsafe(9)


def sheet_payload(sheet_id: str) -> str:
    """Return the QR payload for *sheet_id*."""
    return f"{PAYLOAD_PREFIX}{PAYLOAD_VERSION}:{sheet_id}"


def is_separator_payload(text: str | None) -> bool:
    """True when a decoded QR text marks a DocuElevate separator sheet."""
    return bool(text) and str(text).startswith(PAYLOAD_PREFIX)


def _mm(value: float) -> int:
    return round(value / 25.4 * _DPI)


def _font(size: int) -> Any:  # Pillow font types differ between versions
    from PIL import ImageFont

    for name in ("DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "Arial Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _centered(draw: Any, y: int, text: str, font: Any) -> int:
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    draw.text(((_PAGE_SIZE[0] - (right - left)) // 2 - left, y - top), text, fill=0, font=font)
    return y + (bottom - top)


def render_sheet(
    sheet_id: str, *, footer: str, heading: str = "TRENNBLATT", recipient_line: str | None = None
) -> Image.Image:
    """Render one A4 separator sheet as a black-and-white Pillow image."""
    import segno
    from PIL import Image, ImageDraw

    page = Image.new("L", _PAGE_SIZE, 255)
    draw = ImageDraw.Draw(page)
    y = _centered(draw, _mm(30), heading, _font(_mm(22)))

    qr = segno.make_qr(sheet_payload(sheet_id), error="m", boost_error=False)
    quiet = 4
    modules = qr.symbol_size(scale=1, border=quiet)[0]
    module_px = max(_mm(_QR_MIN_MM) // modules, 4)
    size = modules * module_px
    left = (_PAGE_SIZE[0] - size) // 2
    top = y + _mm(25)
    for row_no, row in enumerate(qr.matrix_iter(scale=1, border=quiet)):
        for col_no, dark in enumerate(row):
            if dark:
                x0, y0 = left + col_no * module_px, top + row_no * module_px
                draw.rectangle((x0, y0, x0 + module_px - 1, y0 + module_px - 1), fill=0)

    y = top + size + _mm(8)
    if recipient_line:
        y = _centered(draw, y, recipient_line, _font(_mm(9))) + _mm(6)
    y = _centered(draw, y, footer, _font(_mm(5)))
    _centered(draw, y + _mm(4), sheet_id, _font(_mm(4)))
    # Repeat the word at the bottom: a sheet fed upside down still carries it near the top.
    _centered(draw, _PAGE_SIZE[1] - _mm(45), heading, _font(_mm(12)))
    return page.convert("1", dither=Image.Dither.NONE)


def _with_color_bands(pdf: bytes, colors: list[str]) -> bytes:
    """Lay a colour band over the empty top and bottom margin of every page, one field per colour.

    The bands are vector shapes on top of the finished sheet, so the QR code
    stays pure black and white. A dark outline keeps them visible in a black-and-white print.
    """
    from fpdf import FPDF
    from pypdf import PdfReader, PdfWriter

    overlay = FPDF(unit="mm", format="A4")
    overlay.set_auto_page_break(False)
    overlay.add_page()
    overlay.set_line_width(0.4)
    margin, height = 10.0, 13.0
    width = (overlay.w - 2 * margin) / len(colors)
    for y in (margin, overlay.h - margin - height):
        for index, name in enumerate(colors):
            paper, ink = TRIBE_COLORS[name]
            overlay.set_fill_color(paper)
            overlay.set_draw_color(ink)
            overlay.rect(margin + index * width, y, width, height, style="DF")
    band = PdfReader(io.BytesIO(bytes(overlay.output()))).pages[0]
    writer = PdfWriter(clone_from=io.BytesIO(pdf))
    for page in writer.pages:
        page.merge_page(band)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def separator_sheets_pdf(
    count: int,
    *,
    footer: str,
    recipient_line: str | None = None,
    sheet_ids: list[str] | None = None,
    colors: list[str] | None = None,
) -> bytes:
    """Return a PDF with *count* separator sheets, each with its own sheet id.

    *sheet_ids* lets the caller choose (and store) the ids; otherwise they are random.
    *colors* are the compartment colours of the people the sheets are for (``TRIBE_COLORS`` names).

    Raises:
        ValueError: If *count* is outside ``MIN_SHEETS``..``MAX_SHEETS``.
    """
    if not MIN_SHEETS <= count <= MAX_SHEETS:
        raise ValueError(f"count must be between {MIN_SHEETS} and {MAX_SHEETS}")
    ids = sheet_ids if sheet_ids is not None else [new_sheet_id() for _ in range(count)]
    if len(ids) != count:
        raise ValueError("one sheet id per sheet")
    pages = [render_sheet(sheet_id, footer=footer, recipient_line=recipient_line) for sheet_id in ids]
    buffer = io.BytesIO()
    pages[0].save(
        buffer,
        format="PDF",
        save_all=True,
        append_images=pages[1:],
        resolution=float(_DPI),
        title="DocuElevate Trennblätter",
    )
    known = [color for color in colors or [] if color in TRIBE_COLORS]
    return _with_color_bands(buffer.getvalue(), known) if known else buffer.getvalue()


def sheet_id_from_payload(text: str | None) -> str | None:
    """Return the sheet id of a separator payload, or ``None`` for any other text."""
    if not is_separator_payload(text):
        return None
    parts = str(text).split(":", 2)
    # Unknown versions and malformed IDs still separate pages. Never pass
    # arbitrary QR text through the worker queue as a recipient identifier.
    if len(parts) != 3 or parts[1] != PAYLOAD_VERSION or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", parts[2]):
        return ""
    return parts[2]


def decode_separator_code(image: Image.Image) -> str | None:
    """Return the sheet id when *image* holds a DocuElevate separator QR code, else ``None``.

    An empty string means a separator code without a readable sheet id.
    """
    import zxingcpp

    for code in zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode):
        sheet_id = sheet_id_from_payload(code.text)
        if sheet_id is not None:
            return sheet_id
    return None


_MAX_EMBEDDED_SIDE = 2000


def _embedded_images(page: Any) -> list[Image.Image]:
    """Return the page's embedded raster images, grayscale and at most ``_MAX_EMBEDDED_SIDE`` px.

    A scanned page is one embedded image, so this reads the scan directly,
    without rendering. Unreadable images are skipped.
    """
    images: list[Image.Image] = []
    try:
        embedded = list(page.images)
    except Exception:  # noqa: BLE001 - an odd image filter must not stop the check
        return images
    for item in embedded:
        try:
            image = item.image.convert("L")
        except Exception:  # noqa: BLE001 - skip an image Pillow cannot decode
            logger.debug("Skipped an unreadable embedded image")
            continue
        if max(image.size) > _MAX_EMBEDDED_SIDE:
            image.thumbnail((_MAX_EMBEDDED_SIDE, _MAX_EMBEDDED_SIDE))
        images.append(image)
    return images


def _rendered_page(pdf_path: str, page_no: int, remaining: float) -> list[Image.Image]:
    """Render page *page_no* (1-based) with poppler, when it is installed."""
    if shutil.which("pdftoppm") is None:
        return []
    from pdf2image import convert_from_path

    return list(
        convert_from_path(
            pdf_path,
            dpi=_DETECT_DPI,
            first_page=page_no,
            last_page=page_no,
            grayscale=True,
            timeout=max(int(remaining), 1),
        )
    )


def _first_code(images: list[Image.Image]) -> str | None:
    for image in images:
        sheet_id = decode_separator_code(image)
        if sheet_id is not None:
            return sheet_id
    return None


def find_separator_codes(pdf_path: str, max_pages: int, timeout: float | None = None) -> dict[int, str]:
    """Return ``{page index: sheet id}`` for the separator sheets in *pdf_path*.

    Each page's embedded scan image is searched for a separator QR code; pages
    without a hit are rendered in grayscale (poppler) and searched again.
    Detection stops when *timeout* seconds (``SPLIT_SEPARATOR_CODE_TIMEOUT_SECONDS``)
    are used up; the pages found so far are dropped then, because a partial
    result would split the scan at only some of its sheets, and the caller falls
    back to the text check. Never raises: a broken PDF returns an empty result.
    """
    if timeout is None:
        timeout = float(getattr(settings, "split_separator_code_timeout_seconds", 60))
    deadline = time.monotonic() + timeout
    found: dict[int, str] = {}
    try:
        from pypdf import PdfReader

        reader = PdfReader(pdf_path)
        for index, page in enumerate(reader.pages[:max_pages]):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.info("Separator code check ran out of time after %d pages", index)
                return {}
            sheet_id = _first_code(_embedded_images(page))
            if sheet_id is None:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    sheet_id = _first_code(_rendered_page(pdf_path, index + 1, remaining))
            if sheet_id is not None:
                found[index] = sheet_id
    except Exception as exc:  # noqa: BLE001 - detection must never fail the scan
        logger.warning("Separator code check failed: %s", type(exc).__name__)
        return {}
    if time.monotonic() > deadline:
        return {}
    return found


def find_separator_pages(pdf_path: str, max_pages: int, timeout: float | None = None) -> set[int]:
    """Return the zero-based indices of the pages of *pdf_path* that are separator sheets."""
    return set(find_separator_codes(pdf_path, max_pages, timeout))


def sheet_before(part_start: int, codes: dict[int, str], skipped: set[int] | list[int]) -> str | None:
    """Return the sheet id of the separator sheet directly in front of a part.

    Only blank or separator pages may lie between the sheet and the part's first
    page; a part with content before it (or no sheet at all) has none.
    """
    skipped_pages = set(skipped)
    page = part_start - 1
    while page >= 0:
        if page in codes:
            return codes[page] or None
        if page not in skipped_pages:
            return None
        page -= 1
    return None
