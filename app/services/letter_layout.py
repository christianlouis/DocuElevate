"""Set an own letter with Typst (#2056): DIN 5008 form B, fold and hole marks, page numbers and two designs.

The template and its free fonts are in ``app/data/letter``. The letter goes there as JSON and is never read as markup,
so nothing a person writes can run or load anything.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import functools
import json
import logging
import re
from pathlib import Path
from typing import Any

from app.services.letter_fonts import OWN_FONT, OwnFont
from app.services.letter_pdf import Address, LetterError
from app.services.letter_text import Block
from app.services.signature import Signature
from app.utils.einvoice_pdf import FONT

logger = logging.getLogger(__name__)

MODERN = "modern"
PREVIEW_DPI = 110
_FOLDER = Path(__file__).resolve().parent.parent / "data" / "letter"
#: A last paragraph up to this length moves to the next page together with the closing.
_SHORT = 500
#: Longer words, for example web addresses, may break anywhere.
_LONG_WORD = re.compile(r"\S{41,}")

#: Layouts, colours, fonts and the templates, which are only named choices of them.
LOOKS: dict[str, Any] = json.loads((_FOLDER / "looks.json").read_text(encoding="utf-8"))
INFOS = ("block", "line")
_COLOUR = re.compile(r"#[0-9a-f]{6}")
#: ``template``, for an own template its ``name``, and where it differs from the template ``layout``, ``colour``, ``font``, ``info`` and ``justify``.
Look = dict[str, Any]


@functools.lru_cache(maxsize=1)
def _free_fonts() -> Any:
    return _fonts()


#: A piece of text and whether it is a gap.
Piece = tuple[str, bool]


def _fonts(own: Path | None = None) -> Any:
    """Return the fonts of the template and, for rare characters, DejaVu Sans of the system."""
    import typst

    fonts = _FOLDER / "fonts"
    if not any(fonts.glob("*.ttf")):
        raise LetterError("font")
    paths = [fonts, *([FONT.parent] if FONT.is_file() else [])]
    if own is not None:
        paths.append(own)
    return typst.Fonts(include_system_fonts=False, include_embedded_fonts=False, font_paths=paths)


def look_of(chosen: Look) -> Look:
    """Return every choice of a look. What is missing or unknown comes from its template."""
    name = chosen.get("template") if chosen.get("template") in LOOKS["templates"] else MODERN
    look = {key: value for key, value in LOOKS["templates"][name].items() if key != "mood"}
    known: dict[str, Any] = {"layout": LOOKS["layouts"], "font": LOOKS["fonts"], "info": INFOS}
    look |= {key: chosen[key] for key, values in known.items() if chosen.get(key) in values}
    if OWN_FONT.fullmatch(str(chosen.get("font") or "")):
        look["font"] = chosen["font"]
    colour = str(chosen.get("colour") or "")
    if colour in LOOKS["colours"] or _COLOUR.fullmatch(colour):
        look["colour"] = colour
    if isinstance(chosen.get("justify"), bool):
        look["justify"] = chosen["justify"]
    own = str(chosen.get("name") or "")[:40]
    return {"template": name, **look, **({"name": own} if own else {})}


def _drawn(chosen: Look, families: tuple[str, str] | None) -> dict[str, Any]:
    """Return the look for the template. Without its files, an own font gives way to the one of the template."""
    look = look_of(chosen)
    known = LOOKS["fonts"]
    font = known[look["font"] if look["font"] in known else LOOKS["templates"][look["template"]]["font"]]
    if families:
        font = {"text": families[0], "head": families[1], "size": 11}
    return look | {"colour": LOOKS["colours"].get(look["colour"], look["colour"]), "font": font}


def _initials(name: str) -> str:
    """Return up to two letters for the monogram."""
    words = [word for word in re.split(r"[\s-]+", name) if word[:1].isalnum()]
    return "".join(word[0] for word in (words if len(words) < 3 else [words[0], words[-1]])).upper()


def _soft(parts: list[Any]) -> list[Any]:
    """Let very long words break instead of leaving the page. Takes pieces with or without a style."""
    return [
        (_LONG_WORD.sub(lambda word: "\u200b".join(re.findall(".{1,20}", word.group(0))), text), *rest)
        for text, *rest in parts
    ]


def _soft_block(block: Block) -> Block:
    """Return a block whose long words may break."""
    parts = {key: [_soft(line) for line in block[key]] for key in ("lines", "items", "head") if key in block}
    if "rows" in block:
        parts["rows"] = [[_soft(cell) for cell in row] for row in block["rows"]]
    return block | parts


def _breaking(value: str) -> str:
    """Let a long e-mail address break after its signs instead of leaving its column."""
    return re.sub(r"(?<=[@.\-_])(?=\S)", "\u200b", value) if len(value) > 22 else value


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
    blocks: list[Block],
    closing: str,
    facts: list[tuple[str, str]],
    under_name: str = "",
    behalf: str = "",
    look: Look | None = None,
    signature: Signature | None = None,
    space: bool = False,
    own_font: OwnFont | None = None,
    enclosures: list[str] | None = None,
    picture_dpi: int | None = None,
) -> bytes:
    """Return the letter as a PDF whose address stands in the window of an envelope. The same letter gives the same bytes.

    Args:
        sender: Who writes.
        recipient: Who gets it. Missing parts appear as gaps.
        day: The date of the letter.
        subject: The subject in pieces.
        blocks: The text, see :func:`app.services.letter_text.blocks`.
        closing: The words above the signature.
        facts: Label and value for the block on the right, below the date.
        under_name: A line below the typed name.
        behalf: "in Vertretung von ..." for a letter in somebody else's name, below the subject and the typed name.
        look: What the person chose, see :func:`look_of`.
        signature: The picture above the typed name.
        space: Leave room to sign by hand instead.
        own_font: The files, when the look names an own font.
        enclosures: The names of the documents behind the letter, listed below the name.
        picture_dpi: Return the first page as a PNG in this resolution instead. This needs no other program.

    Raises:
        LetterError: The fonts are missing, an address line is too long, or the letter cannot be set.
    """
    import typst

    street = [part for part in (sender.street, f"{sender.zip} {sender.city}".strip()) if part]
    known = sender.name and sender.street and sender.zip and sender.city
    text = [_soft_block(block) for block in blocks] or [{"kind": "text", "lines": [[("Text fehlt", True, "")]]}]
    ending = text[-1].get("lines") or text[-1].get("items") or [cell for row in text[-1]["rows"] for cell in row]
    last = sum(len(piece[0]) for line in ending for piece in line)
    letter: dict[str, Any] = {
        "look": _drawn(look or {}, own_font.families if own_font else None),
        "title": "".join(piece[0] for piece in subject),
        "day": {"year": day.year, "month": day.month, "day": day.day},
        "date": f"{day:%d.%m.%Y}",
        "running": f"{sender.name} an {recipient.name}",
        "sender": {
            "name": sender.name,
            "extra": sender.extra,
            "under": [line for line in (under_name, behalf) if line],
            "address": [(" · ".join(street), False)] if known else [("Absender unvollständig", True)],
            "stacked": [[(part, False)] for part in street] if known else [[("Absender unvollständig", True)]],
            "initials": _initials(sender.name),
            "line": " · ".join(dataclasses.replace(sender, extra="").lines()),
        },
        "recipient": _recipient(recipient),
        "facts": [("Datum", f"{day:%d.%m.%Y}"), *((label, _breaking(value)) for label, value in facts)],
        "capacity": behalf[:1].upper() + behalf[1:],
        "subject": _soft(subject) or [("Betreff fehlt", True)],
        "blocks": text,
        "keep_last": last <= _SHORT and len(ending) <= 8,
        "closing": closing,
        "enclosures": [_soft([(one, False)])[0][0] for one in enclosures or []],
        "signature": "space" if space else None,
    }
    if signature is not None:
        letter["signature"] = {"png": list(signature.png), "width": signature.width_mm}
    try:
        with own_font.folder() if own_font else contextlib.nullcontext() as folder:
            result = typst.compile(
                str(_FOLDER / "letter.typ"),
                root=str(_FOLDER),
                font_paths=_fonts(folder) if folder else _free_fonts(),
                ignore_system_fonts=True,
                sys_inputs={"letter": json.dumps(letter, ensure_ascii=False)},
                timestamp=int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC).timestamp()),
                format="png" if picture_dpi else "pdf",
                ppi=picture_dpi,
            )
            return result[0] if isinstance(result, list) else result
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


def page_image(pdf: bytes, page: int, dpi: int = PREVIEW_DPI) -> bytes:
    """Return one page as a PNG.

    Raises:
        LetterError: Poppler is missing or cannot draw the page.
    """
    import io

    from pdf2image import convert_from_bytes
    from pdf2image.exceptions import PDFInfoNotInstalledError

    try:
        image = convert_from_bytes(pdf, dpi=dpi, first_page=page, last_page=page, timeout=30)[0]
    except PDFInfoNotInstalledError as exc:
        logger.error("Letters need poppler (pdfinfo, pdftoppm) on this server")
        raise LetterError("preview") from exc
    except Exception as exc:  # noqa: BLE001 - poppler reports a broken page in many ways
        raise LetterError("pdf") from exc
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()
