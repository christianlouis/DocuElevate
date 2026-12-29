"""Whether a PDF carries an electronic signature. Any later change to such a file would break the signature."""

from __future__ import annotations

import mmap
import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.models import FileRecord


def is_signed_data(data: bytes | mmap.mmap) -> bool:
    """Return whether the PDF in memory is signed. The two entries of a signature always stand there as plain text."""
    return data[:1024].find(b"%PDF-") >= 0 and data.find(b"/ByteRange") >= 0 and data.find(b"/Contents") >= 0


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
