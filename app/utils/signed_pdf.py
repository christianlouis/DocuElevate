"""Whether a PDF carries an electronic signature. Any later change to such a file would break the signature."""

from __future__ import annotations

import mmap
import os


def is_signed(path: str | os.PathLike[str] | None) -> bool:
    """Return whether the PDF is signed. The two entries of a signature always stand in the file as plain text."""
    if not isinstance(path, (str, os.PathLike)):
        return False
    try:
        with open(path, "rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            return data[:1024].find(b"%PDF-") >= 0 and data.find(b"/ByteRange") >= 0 and data.find(b"/Contents") >= 0
    except (OSError, ValueError):
        return False
