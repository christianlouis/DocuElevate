"""Prepare temporary PDFs for individual destination deliveries."""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from io import BytesIO
from pathlib import Path

from app.config import settings
from app.utils.pdf_repair import _run
from app.utils.signed_pdf import is_signed

logger = logging.getLogger(__name__)


def shrink_pdf(
    file_path: str, target_bytes: int, *, budget_seconds: float = 240, best_effort: bool = False
) -> bytes | None:
    """Try lower resolutions in order, sharing a single wall-clock deadline.

    With ``best_effort`` the smallest result is returned even when it is still
    above ``target_bytes``, as long as it is smaller than the source. The caller
    then splits that copy into parts instead of the larger original. A signed PDF is never made smaller.
    """
    if is_signed(file_path):
        return None
    deadline = time.monotonic() + budget_seconds
    if target_bytes <= 0:
        return None
    best: bytes | None = None
    source_size = os.path.getsize(file_path)
    profiles = ("screen",) if os.path.getsize(file_path) > 4 * target_bytes else ("ebook", "screen")
    with tempfile.TemporaryDirectory() as directory:
        for profile in profiles:
            output = Path(directory) / f"{profile}.pdf"
            remaining = deadline - time.monotonic()
            if remaining < 30:
                break
            command = [
                "gs",
                "-sDEVICE=pdfwrite",
                f"-dPDFSETTINGS=/{profile}",
                "-dNOPAUSE",
                "-dBATCH",
                "-dSAFER",
                "-dQUIET",
                f"-sOutputFile={output}",
                "-f",
                os.path.abspath(file_path),
            ]
            if not _run(command, timeout=remaining):
                return best
            if not output.is_file() or output.stat().st_size <= 0:
                continue
            size = output.stat().st_size
            if size <= target_bytes:
                return output.read_bytes()
            if best_effort and size < (len(best) if best is not None else source_size):
                best = output.read_bytes()
    return best


class SmallerCopyNeeded(Exception):
    """Signal that the upload worker must hand off a size-limited delivery."""

    def __init__(self, target_bytes: int, message: str, *, split_fallback: bool = False) -> None:
        super().__init__(message)
        self.target_bytes = target_bytes
        # The destination splits oversized PDFs, so a copy above the target is still useful.
        self.split_fallback = split_fallback


def size_message(reason: str, size: int, limit: int) -> str:
    """Include the effective sizes in an oversize error."""
    return f"{reason} ({size / 1048576:.1f} MB, limit {limit / 1048576:.1f} MB)"


def stored_delivery_source(filename: str | None) -> Path | None:
    """Only single-user installations may fall back to legacy filename lookup."""
    source = Path(filename) if filename else None
    if source and source.is_file() and not source.is_symlink():
        if not settings.multi_user_enabled or source.resolve().is_relative_to(
            (Path(settings.workdir) / "processed").resolve()
        ):
            return source
    if settings.multi_user_enabled or (source and source.is_symlink()):
        # A hash or original filename cannot establish ownership in a shared directory.
        raise ValueError("Missing or unsafe processed file")
    return None


def delivery_path(file_id: int, destination: str) -> Path:
    """Return a path for a disposable copy, never derived from an uploaded filename."""
    if not re.fullmatch(r"upload_to_user_integration_[0-9]+", destination):
        raise ValueError("Invalid delivery destination")
    return Path(settings.workdir) / "tmp" / "delivery" / str(int(file_id)) / f"{destination}-shrink.pdf"


def discard_delivery_copies(file_id: int, destination: str | None = None) -> None:
    """Remove only prepared PDFs, after a successful delivery or file deletion."""
    directory = Path(settings.workdir) / "tmp" / "delivery" / str(int(file_id))
    paths = (
        [delivery_path(file_id, destination)]
        if destination
        else directory.glob("upload_to_user_integration_*-shrink.pdf")
    )
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # Cleanup cannot turn an accepted upload into a second delivery.
            logger.warning("Could not remove temporary delivery copy for file %d", file_id)


def optimize_pdf_bytes(file_path: str) -> bytes | None:
    """Return a smaller lossless copy, preserving the complete PDF structure.

    Signed PDFs are left untouched because rewriting invalidates their signature.
    ``None`` means no safe smaller copy was produced.
    """
    from pypdf import PdfReader, PdfWriter

    with open(file_path, "rb") as stream:
        original = stream.read()
    if b"/ByteRange" in original:
        return None
    reader = PdfReader(BytesIO(original))
    writer = PdfWriter(clone_from=reader)
    writer.compress_identical_objects()
    output = BytesIO()
    writer.write(output)
    optimized = output.getvalue()
    return optimized if len(optimized) < len(original) else None
