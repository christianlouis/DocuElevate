"""Set an own letter with Typst (#2056): DIN 5008 form B, fold and hole marks, page numbers and two designs.

The template and its free fonts are in ``app/data/letter``. The letter goes there as JSON and is never read as markup,
so nothing a person writes can run or load anything.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import re
from pathlib import Path
from typing import Any

from app.services.letter_pdf import Address, LetterError
from app.services.signature import Signature
from app.utils.einvoice_pdf import FONT

logger = logging.getLogger(__name__)

MODERN = "modern"
CLASSIC = "classic"
DESIGNS = (MODERN, CLASSIC)
PREVIEW_DPI = 110
_FOLDER = Path(__file__).resolve().parent.parent / "data" / "letter"
#: A last paragraph up to this length moves to the next page together with the closing.
_SHORT = 500
#: Longer words, for example web addresses, may break anywhere.
_LONG_WORD = re.compile(r"\S{41,}")

#: A piece of text and whether it is a gap.
Piece = tuple[str, bool]


@functools.lru_cache(maxsize=1)
def _fonts() -> Any:
    """Return the fonts of the template and, for rare characters, DejaVu Sans of the system."""
    import typst

    fonts = _FOLDER / "fonts"
    if not any(fonts.glob("*.ttf")):
        raise LetterError("font")
    paths = [fonts, *([FONT.parent] if FONT.is_file() else [])]
    return typst.Fonts(include_system_fonts=False, include_embedded_fonts=False, font_paths=paths)


def _soft(parts: list[Piece]) -> list[Piece]:
    """Let very long words break instead of leaving the page."""
    return [
        (_LONG_WORD.sub(lambda word: "\u200b".join(re.findall(".{1,20}", word.group(0))), text), gap)
        for text, gap in parts
    ]


def _recipient(address: Address) -> list[list[Piece]]:
    """Return the lines for the window, with a gap for each part that is missing."""
    postcode: list[Piece] = [(address.zip, False)] if address.zip or address.country else [("PLZ fehlt", True)]
    town: Piece = (address.city, False) if address.city else ("Ort fehlt", True)
    lines: list[list[Piece]] = [[(address.name, False) if address.name else ("Name fehlt", True)]]
    if address.extra:
        lines.append([(address.extra, False)])
    lines.append([(address.street, False) if address.street else ("Straße fehlt", True)])
    lines.append([*postcode, (" ", False), town] if postcode[0][0] else [town])
    if address.country:
        lines.append([(address.country.upper(), False)])
    return lines


def typeset(
    *,
    sender: Address,
    recipient: Address,
    day: dt.date,
    subject: list[Piece],
    paragraphs: list[list[list[Piece]]],
    closing: str,
    facts: list[tuple[str, str]],
    design: str = MODERN,
    signature: Signature | None = None,
    space: bool = False,
) -> bytes:
    """Return the letter as a PDF whose address stands in the window of an envelope. The same letter gives the same bytes.

    Args:
        sender: Who writes.
        recipient: Who gets it. Missing parts appear as gaps.
        day: The date of the letter.
        subject: The subject in pieces.
        paragraphs: The text: paragraphs of lines of pieces.
        closing: The words above the signature.
        facts: Label and value for the block on the right, below the date.
        design: One of :data:`DESIGNS`.
        signature: The picture above the typed name.
        space: Leave room to sign by hand instead.

    Raises:
        LetterError: The fonts are missing, an address line is too long, or the letter cannot be set.
    """
    import typst

    street = [part for part in (sender.street, f"{sender.zip} {sender.city}".strip()) if part]
    known = sender.name and sender.street and sender.zip and sender.city
    text = [[_soft(line) for line in paragraph] for paragraph in paragraphs] or [[[("Text fehlt", True)]]]
    last = sum(len(piece[0]) for line in text[-1] for piece in line)
    letter: dict[str, Any] = {
        "design": design if design in DESIGNS else MODERN,
        "title": "".join(piece[0] for piece in subject),
        "day": {"year": day.year, "month": day.month, "day": day.day},
        "date": f"{day:%d.%m.%Y}",
        "running": f"{sender.name} an {recipient.name}",
        "sender": {
            "name": sender.name,
            "address": [(" · ".join(street), False)] if known else [("Absender unvollständig", True)],
            "line": " · ".join(sender.lines()),
        },
        "recipient": _recipient(recipient),
        "facts": [("Datum", f"{day:%d.%m.%Y}"), *facts],
        "subject": _soft(subject) or [("Betreff fehlt", True)],
        "paragraphs": text,
        "keep_last": last <= _SHORT and len(text[-1]) <= 8,
        "closing": closing,
        "signature": "space" if space else None,
    }
    if signature is not None:
        letter["signature"] = {"png": list(signature.png), "width": signature.width_mm}
    try:
        return typst.compile(
            str(_FOLDER / "letter.typ"),
            root=str(_FOLDER),
            font_paths=_fonts(),
            ignore_system_fonts=True,
            sys_inputs={"letter": json.dumps(letter, ensure_ascii=False)},
            timestamp=int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC).timestamp()),
        )
    except typst.TypstError as exc:
        if "address_long" in str(exc):
            raise LetterError("address_long") from exc
        # The message may quote the letter, so only its kind goes into the log.
        logger.error("A letter could not be set (%s)", type(exc).__name__)
        raise LetterError("layout") from None


def page_count(pdf: bytes) -> int:
    """Return the number of pages."""
    import io

    from pypdf import PdfReader

    return len(PdfReader(io.BytesIO(pdf)).pages)


def page_image(pdf: bytes, page: int) -> bytes:
    """Return one page as a PNG.

    Raises:
        LetterError: Poppler is missing or cannot draw the page.
    """
    import io

    from pdf2image import convert_from_bytes
    from pdf2image.exceptions import PDFInfoNotInstalledError

    try:
        image = convert_from_bytes(pdf, dpi=PREVIEW_DPI, first_page=page, last_page=page, timeout=30)[0]
    except PDFInfoNotInstalledError as exc:
        logger.error("Letters need poppler (pdfinfo, pdftoppm) on this server")
        raise LetterError("preview") from exc
    except Exception as exc:  # noqa: BLE001 - poppler reports a broken page in many ways
        raise LetterError("pdf") from exc
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()
