"""Own fonts for letters (#2060): checked, kept in the database for their owner alone, and never handed out again.

Font files of the branding are public, which most licences forbid. These here only ever go into the letters of the person
who uploaded them, as the subset a PDF needs.
"""

from __future__ import annotations

import contextlib
import io
import logging
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from app.models import LetterFont

logger = logging.getLogger(__name__)

PREFIX = "own:"
MAX_BYTES = 5 * 1024 * 1024
MAX_OWN = 10
OWN_FONT = re.compile(r"own:[1-9][0-9]{0,9}")
_REQUIRED = ("cmap", "head", "hhea", "hmtx", "maxp", "name", "OS/2")
#: Bits of ``OS/2.fsType``: embedding is forbidden, or allowed for pictures of the letters only.
_RESTRICTED, _OPEN, _BITMAP_ONLY = 0x0002, 0x000C, 0x0200


class FontError(Exception):
    """Why a font cannot be used. ``key`` names the text for the person."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


@dataclass(frozen=True)
class OwnFont:
    """The files of one font. Without a bold one, headings are set in the regular one."""

    regular: bytes
    bold: bytes | None
    families: tuple[str, str] = ("", "")

    @contextlib.contextmanager
    def folder(self) -> Iterator[Path]:
        """Lay the files into a private folder for as long as a letter is set."""
        with tempfile.TemporaryDirectory(prefix="letter-font-") as name:
            folder = Path(name)
            for style, data in (("regular", self.regular), ("bold", self.bold)):
                if data:
                    (folder / f"{style}.font").with_suffix(".otf" if data[:4] == b"OTTO" else ".ttf").write_bytes(data)
            yield folder


def check(data: bytes) -> None:
    """Make sure the file is a TTF or OTF that may be embedded, before the layout engine ever sees it.

    Raises:
        FontError: It is too large, broken, of another kind, or its maker forbids embedding.
    """
    from fontTools.ttLib import TTFont

    if len(data) > MAX_BYTES:
        raise FontError("size")
    if data[:4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
        raise FontError("kind")
    try:
        with TTFont(io.BytesIO(data), lazy=True, recalcBBoxes=False, recalcTimestamp=False) as font:
            if any(table not in font for table in _REQUIRED) or not ("glyf" in font or "CFF " in font):
                raise FontError("broken")
            variable = "fvar" in font
            letters = font.getBestCmap() or {}
            rights = int(font["OS/2"].fsType)
            for table in _REQUIRED:
                font[table]  # noqa: B018 - reading it is the check
            glyphs = font.getGlyphSet()
            for letter in "aeinrstAEß":
                if ord(letter) in letters:
                    glyphs[letters[ord(letter)]]  # noqa: B018
    except FontError:
        raise
    except Exception as exc:  # noqa: BLE001 - a broken file fails in many ways
        logger.info("An uploaded font could not be read (%s)", type(exc).__name__)
        raise FontError("broken") from None
    if variable:
        raise FontError("variable")
    if any(ord(letter) not in letters for letter in "abcxyzABCXYZ0123456789"):
        raise FontError("letters")
    if (rights & _RESTRICTED and not rights & _OPEN) or rights & _BITMAP_ONLY:
        raise FontError("rights")


def _families(files: OwnFont) -> tuple[str, str]:
    """Return the family of the text and the one of headings, as the layout engine names them."""
    import typst

    found: dict[str, str] = {}
    for style, data in (("regular", files.regular), ("bold", files.bold)):
        if not data:
            continue
        with OwnFont(data, None).folder() as folder:
            fonts = typst.Fonts(include_system_fonts=False, include_embedded_fonts=False, font_paths=[folder])
            names = fonts.families()
        if len(names) != 1:
            raise FontError("broken")
        found[style] = names[0]
    return found["regular"], found.get("bold", found["regular"])


def store(db: Session, owner_id: str, name: str, regular: bytes, bold: bytes | None) -> LetterFont:
    """Check the files and keep them. The caller commits.

    Raises:
        FontError: A file cannot be used, or the person has too many fonts.
    """
    if db.query(LetterFont).filter_by(owner_id=owner_id).count() >= MAX_OWN:
        raise FontError("too_many")
    for data in (regular, bold):
        if data is not None:
            check(data)
    text, head = _families(OwnFont(regular, bold))
    row = LetterFont(owner_id=owner_id, name=name, family=text, bold_family=head, regular=regular, bold=bold)
    db.add(row)
    db.flush()
    return row


def fonts_of(db: Session, owner_id: str) -> list[dict[str, str | int]]:
    """Return the names of the person's fonts, never the files."""
    rows = (
        db.query(LetterFont.id, LetterFont.name).filter(LetterFont.owner_id == owner_id).order_by(LetterFont.name).all()
    )
    return [{"id": row.id, "name": row.name, "font": f"{PREFIX}{row.id}"} for row in rows]


def find(db: Session, owner_id: str, font: str) -> LetterFont | None:
    """Return the font a look names, if it belongs to this person."""
    if not OWN_FONT.fullmatch(font):
        return None
    return db.query(LetterFont).filter_by(owner_id=owner_id, id=int(font.removeprefix(PREFIX))).first()


def load(db: Session, owner_id: str, font: str) -> OwnFont | None:
    """Return the files for a letter of this person."""
    row = find(db, owner_id, font)
    if row is None:
        return None
    return OwnFont(bytes(row.regular), bytes(row.bold) if row.bold else None, (str(row.family), str(row.bold_family)))


def remove(db: Session, owner_id: str, font_id: int) -> bool:
    """Delete a font. Open letters that used it fall back to the font of their template. The caller commits."""
    return db.query(LetterFont).filter_by(owner_id=owner_id, id=font_id).delete() > 0
