"""Documents that go out behind an own letter (#2065): chosen by its author, listed below the text, put behind it.

The draft keeps only the number of each document and the name it has in the letter. The document itself is read when the
letter is shown as a PDF or filed, and never changed.
"""

from __future__ import annotations

import io
from collections.abc import Iterable
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord
from app.services.letter_pdf import MAX_BYTES, MAX_SHEETS, LetterError, upright_a4
from app.utils.signed_pdf import add_page

#: So many documents may go along with one letter.
MOST = 10
#: So long may the name of an enclosure in the letter be.
MAX_TITLE = 120

Enclosure = dict[str, Any]


def _belongs(record: FileRecord | None, author: str) -> bool:
    """Whether the document is still there and still the author's."""
    if record is None or record.deleted_at is not None:
        return False
    return not settings.multi_user_enabled or record.owner_id == author


def _pages_of(path: str) -> Any:
    """Return the pages of a PDF.

    Raises:
        LetterError: The PDF is locked, empty or broken.
    """
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise LetterError("locked")
        if not len(reader.pages):
            raise LetterError("pdf")
    except (PyPdfError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LetterError("pdf") from exc
    return reader.pages


def take(db: Session, author: str, chosen: Iterable[tuple[int, str | None]]) -> list[Enclosure]:
    """Return the chosen documents as the draft keeps them, in the order of the person.

    Raises:
        LetterError: One of them is not the author's any more, has no PDF that can be printed, or there are too many pages.
    """
    from app.services.letters import printable

    kept: list[Enclosure] = []
    for file_id, title in chosen:
        record = db.get(FileRecord, file_id)
        if not _belongs(record, author):
            raise LetterError("enclosure_gone")
        name = " ".join((title or str(record.document_title or record.original_filename or "")).split())
        pages = len(_pages_of(printable(db, record)))
        kept.append({"file_id": file_id, "title": name[:MAX_TITLE] or f"#{file_id}", "pages": pages})
    if sum(one["pages"] for one in kept) > MAX_SHEETS * 2:
        raise LetterError("too_long", sheets=MAX_SHEETS)
    return kept


def lost(db: Session, author: str, kept: Iterable[Enclosure]) -> set[int]:
    """Return the numbers of the documents that are gone or belong to somebody else by now."""
    return {one["file_id"] for one in kept if not _belongs(db.get(FileRecord, one["file_id"]), author)}


def records(db: Session, author: str, kept: Iterable[Enclosure]) -> list[FileRecord]:
    """Return the documents.

    Raises:
        LetterError: One of them is gone.
    """
    found = [db.get(FileRecord, one["file_id"]) for one in kept]
    if not all(_belongs(record, author) for record in found):
        raise LetterError("enclosure_gone")
    return [record for record in found if record is not None]


def put_behind(db: Session, letter: bytes, enclosed: Iterable[FileRecord]) -> bytes:
    """Return the letter with the pages of the documents behind it, each as an upright A4 page.

    Raises:
        LetterError: A document cannot be printed, or the letter gets too large.
    """
    from pypdf import PdfReader, PdfWriter
    from pypdf.errors import PyPdfError

    from app.services.letters import printable

    enclosed = list(enclosed)
    if not enclosed:
        return letter
    buffer = io.BytesIO()
    try:
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(letter)))
        for record in enclosed:
            for page in _pages_of(printable(db, record)):
                add_page(writer, upright_a4(page))
        writer.write(buffer)
    except (PyPdfError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LetterError("pdf") from exc
    if buffer.tell() > MAX_BYTES:
        raise LetterError("too_large", mb=MAX_BYTES // 1024 // 1024)
    return buffer.getvalue()
