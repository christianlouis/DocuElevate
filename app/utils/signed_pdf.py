"""Whether a PDF carries an electronic signature. Any later change to such a file would break the signature."""

from __future__ import annotations

import mmap
import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pypdf import PdfWriter

    from app.models import FileRecord


#: Name of the field with the time stamp that DocuElevate puts into its own filed copies (``archive_pdf.py``).
STAMP_FIELD = "DocuElevateArrival"
_BYTE_RANGE = b"/ByteRange"


def is_signed_data(data: bytes | mmap.mmap) -> bool:
    """Return whether the PDF in memory is signed. The two entries of a signature always stand there as plain text.

    The time stamp that DocuElevate itself put into a filed copy does not count: such a copy may be made again.
    """
    if data[:1024].find(b"%PDF-") < 0 or data.find(b"/Contents") < 0:
        return False
    first = data.find(_BYTE_RANGE)
    if first < 0:
        return False
    return data.find(f"({STAMP_FIELD})".encode()) < 0 or data.find(_BYTE_RANGE, first + 1) >= 0


def add_page(writer: PdfWriter, page: Any) -> Any:
    """Copy *page* into *writer* and return the copy.

    DocuElevate's own time stamp is left out: it holds only for the file it was made for.
    """
    from pypdf.generic import ArrayObject, NameObject

    if hasattr(page, "get") and (entry := page.get("/Annots")) is not None:
        annotations = entry.get_object() or []
        kept = [item for item in annotations if item.get_object().get("/T") != STAMP_FIELD]
        if len(kept) < len(annotations):
            page[NameObject("/Annots")] = ArrayObject(kept)
    return writer.add_page(page)


def is_signed(path: str | os.PathLike[str] | None) -> bool:
    """Return whether the PDF is signed.

    A rewritten copy can keep the entries although its signature is broken, so this never proves a valid signature.
    """
    if not isinstance(path, (str, os.PathLike)):
        return False
    try:
        with open(path, "rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return is_signed_data(data)
    except (OSError, ValueError):
        return False


def signed_file(record: FileRecord) -> str | None:
    """Return the signed PDF of a document, or ``None``.

    The original comes first: a processed copy from before signed files were left alone has a broken signature. Only a
    letter that came back signed has an unsigned original, and then its processed copy is the signed one.
    """
    return next((path for path in (record.original_file_path, record.processed_file_path) if is_signed(path)), None)


def deliver_whole(file_path: str, cfg: dict[str, Any], *, link: bool) -> dict[str, Any]:
    """Return the settings of a destination for this file: a signed PDF is neither made smaller nor cut into parts.

    With *link* a link takes the place of the parts. Otherwise a file that is too large fails with its size.
    """
    if not is_signed(file_path):
        return cfg
    policy = str(cfg.get("size_policy") or cfg.get("oversize_policy") or "stop").lower()
    mode = cfg.get("_delivery_override")
    return cfg | {
        "shrink_pdf": False,
        "_prepared_copy": None,
        "size_policy": ("link" if link else "stop") if policy == "split" else policy,
        "_delivery_override": mode if mode == "link" else None,
    }
