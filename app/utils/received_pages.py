"""Pick the file whose pages go into a new document: the received one, with its pages as a person chose (#2086).

A letter cut from a stack, or a document merged from single pages, is processed from the start again. So it is made
from the file that came in and not from the finished copy, which was already straightened, cropped and rewritten.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Iterable
from typing import Any

import pikepdf

from app.models import FileRecord
from app.utils.page_turns import PageEdits, apply_edits, stored_edits
from app.utils.pdf_security import open_pdf_reader

logger = logging.getLogger(__name__)


def page_total(path: str | None) -> int | None:
    """Return the number of pages, or None when *path* is no readable PDF."""
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "rb") as stream:
            return len(open_pdf_reader(stream).pages)
    except Exception as exc:  # noqa: BLE001 - not a readable PDF, the caller tries the next copy
        logger.info("A stored copy cannot be read as a PDF: %s", type(exc).__name__)
        return None


def file_to_cut(record: FileRecord, shown: str | None, page_count: int | None) -> tuple[str, PageEdits | None] | None:
    """Return the file to take the pages from and how they have to stand, or None without a usable file.

    The received file comes first, but only when it has the pages the person saw. A photo or an Office file has
    none, so there the PDF made from it is used, whose pages stand as chosen already.

    Args:
        shown: The PDF the page pictures came from.
        page_count: How many pages the person saw.
    """
    received = str(record.original_file_path) if record.original_file_path else None
    if page_count is None:
        return None
    if received and (total := page_total(received)) is not None:
        edits = stored_edits(record)
        if edits is None or edits == PageEdits.turned([0] * page_count):
            edits = None
        if page_count == (len(edits.pages) if edits else total) and (edits is None or edits.total == total):
            return received, edits
    if shown and page_total(shown) == page_count:
        return shown, None
    return None


def edited_copy(source: str, edits: PageEdits, target: str, groups: Iterable[Iterable[int]]) -> str:
    """Write *source* with its pages as chosen to *target*. The received file is only read.

    *groups* are the pages (0-based) that end up in the same new document.

    Raises:
        ValueError: The pages cannot be changed.
    """
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copyfile(source, target)
    try:
        apply_edits(target, edits, groups)
    except pikepdf.PdfError as exc:
        os.unlink(target)
        raise ValueError("the pages cannot be changed") from exc
    return target


def text_on_some_pages(path: str) -> bool:
    """Tell whether pages with and without text stand side by side.

    A received scan often has no text, unlike its finished copy. With one other page that has some, the document would
    pass as read, and the scan would never be recognized.
    """
    with open(path, "rb") as stream:
        found = set()
        for page in open_pdf_reader(stream).pages:
            try:
                found.add(bool(page.extract_text().strip()))
            except Exception as exc:  # noqa: BLE001 - a page nobody can read counts as one without text
                logger.info("The text of a page cannot be read: %s", type(exc).__name__)
                found.add(False)
            if len(found) == 2:
                return True
    return False


def with_edits(facts: dict[str, Any], edits: PageEdits | None) -> dict[str, Any]:
    """Name the pages in ``facts["pages"]`` by their number in the received file, and what was done to each.

    A page that was only turned gets its angle, any other change is written out.
    """
    if edits is None:
        return facts
    chosen = [edits.pages[place - 1] for place in facts["pages"]]
    facts = facts | {"pages": [page.page for page in chosen]}
    changes = [page.to_data() if page.mirror or page.crop else page.turn for page in chosen]
    return facts | {"turns": changes} if any(changes) else facts
