"""Turn the filed copy of a document into PDF/A with a time stamp inside.

The conversion must not change what a person sees or copies. Most files only miss the formal parts of PDF/A; those are
added without touching text, fonts or pictures. The others go through Ghostscript. Either way the result only replaces
the ordinary copy when it passes the check for PDF/A, looks the same, and gives the same words with the same spaces.
Otherwise the document is filed as before.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from app.config import settings
from app.utils.signed_pdf import STAMP_FIELD, is_signed

logger = logging.getLogger(__name__)

MAX_BYTES = 200 * 1024 * 1024
MAX_PAGES = 500
#: Seconds for one document, without the wait for the time stamping service.
BUDGET = 240
#: Average difference of a pixel (0 to 255) on any part of a page up to which two pages count as equal. Another way to
#: smooth the edges of letters stays far below, a missing word or picture is above.
_SAME_LOOK = 24
_PDFA = "2b"


class ArchiveError(Exception):
    """The document stays an ordinary PDF. The text is a short reason without contents of the document."""


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 1:
        raise ArchiveError("took too long")
    return left


def _add_formal_parts(source: Path, target: Path) -> bool:
    """Declare *source* as PDF/A when that is all it lacks. Text, fonts and pictures stay byte for byte."""
    import pikepdf
    from pikepdf import pdfa

    try:
        with pikepdf.open(source, conversion_mode="explicit") as pdf:
            # Which page opens first is a wish of the author, not a part of the document. PDF/A checks reject it.
            for key in ("/OpenAction", "/ViewerPreferences"):
                if key in pdf.Root:
                    del pdf.Root[key]
            pdfa.save(pdf, target, _PDFA, output_intent="sRGB")
        return True
    except (pdfa.PdfaError, pikepdf.PdfError, ValueError, NotImplementedError):
        target.unlink(missing_ok=True)
        return False


def _rebuild(source: Path, target: Path, deadline: float) -> None:
    """Let OCRmyPDF and Ghostscript write the PDF anew: they embed missing fonts and convert colours."""
    import pikepdf
    from pikepdf import pdfa

    rebuilt = target.with_name("rebuilt.pdf")
    program = shutil.which("ocrmypdf")
    if program is None:
        raise ArchiveError("ocrmypdf is not installed")
    options = ["--skip-text", "--tesseract-timeout", "0", "--optimize", "0", "--output-type", "pdfa-2", "--quiet"]
    try:
        done = subprocess.run(  # noqa: S603 - fixed program and options, private paths
            [program, *options, "--", str(source), str(rebuilt)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_remaining(deadline),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ArchiveError("took too long") from None
    if done.returncode != 0 or not rebuilt.is_file():
        raise ArchiveError("cannot be converted")
    if _add_formal_parts(rebuilt, target):
        return
    with pikepdf.open(rebuilt) as pdf:
        broken = pdfa.check(pdf, _PDFA).violations
    if broken:
        logger.info("Converted PDF breaks PDF/A: %s", ", ".join(sorted({finding.rule for finding in broken})))
        raise ArchiveError("is not valid PDF/A after the conversion")
    # pikepdf cannot judge some allowed parts, such as Type 3 fonts, spot colours and patterns. It found no violation,
    # and Ghostscript wrote the file as PDF/A. veraPDF agrees on samples of each kind.
    rebuilt.replace(target)


def _poppler_text(path: Path, deadline: float) -> list[list[str]]:
    """Return the words of every page as a reader copies them."""
    program = shutil.which("pdftotext")
    if program is None:
        raise ArchiveError("pdftotext is not installed")
    try:
        done = subprocess.run(  # noqa: S603 - fixed program and options, private path
            [program, "-enc", "UTF-8", str(path), "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_remaining(deadline),
            check=True,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        raise ArchiveError("has text that cannot be read") from None
    return [page.split() for page in done.stdout.decode("utf-8", "replace").split("\f")]


def _compare(before: Path, after: Path, deadline: float) -> None:
    """Refuse a result that looks different or whose text cannot be copied like before.

    Two independent readers look at the text, Poppler and PDFium (the one in Chrome), because each guesses missing
    spaces in its own way.
    """
    import pypdfium2
    from PIL import ImageChops, ImageFilter

    if _poppler_text(before, deadline) != _poppler_text(after, deadline):
        raise ArchiveError("has other words or spaces after the conversion")
    with pypdfium2.PdfDocument(before) as old, pypdfium2.PdfDocument(after) as new:
        if len(old) != len(new):
            raise ArchiveError("has another number of pages after the conversion")
        for page_old, page_new in zip(old, new, strict=True):
            _remaining(deadline)
            words = [page.get_textpage().get_text_range().split() for page in (page_old, page_new)]
            if words[0] != words[1]:
                raise ArchiveError("has other words or spaces after the conversion")
            looks = [
                page.render(scale=0.75).to_pil().convert("RGB").filter(ImageFilter.BoxBlur(4))
                for page in (page_old, page_new)
            ]
            if looks[0].size != looks[1].size:
                raise ArchiveError("has another page size after the conversion")
            bands = ImageChops.difference(*looks).split()
            if max(cast(tuple[int, int], band.getextrema())[1] for band in bands) > _SAME_LOOK:
                raise ArchiveError("looks different after the conversion")


def make_archive_pdf(source: Path, target: Path) -> None:
    """Write *source* as PDF/A-2b to *target*, or raise ``ArchiveError`` and write nothing."""
    import pikepdf

    if is_signed(source):
        raise ArchiveError("is signed and stays as it is")
    if source.stat().st_size > MAX_BYTES:
        raise ArchiveError("is too large")
    deadline = time.monotonic() + BUDGET
    try:
        with pikepdf.open(source) as pdf:
            if pdf.is_encrypted:
                raise ArchiveError("is protected")
            if len(pdf.pages) > MAX_PAGES:
                raise ArchiveError("has too many pages")
            form = pdf.Root.get("/AcroForm")
            if form is not None and len(form.get("/Fields", [])):
                raise ArchiveError("is a form that can be filled in")
        if not _add_formal_parts(source, target):
            _rebuild(source, target, deadline)
        _compare(source, target, deadline)
    except ArchiveError:
        target.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001 - a strange file is filed as it is
        target.unlink(missing_ok=True)
        raise ArchiveError(f"cannot be converted ({type(exc).__name__})") from exc


def add_time_stamp(path: Path, *, wait: float) -> datetime:
    """Put a document time stamp (PAdES) into the PDF, which must not be changed afterwards.

    Raises:
        StampError: The service gave no usable stamp within *wait* seconds. The file is as before.
    """
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.sign.signers import PdfTimeStamper
    from pyhanko.sign.timestamps import TimeStamper

    from app.utils.arrival_stamp import StampError, request_token, token_time

    class Service(TimeStamper):
        token: Any = None

        async def async_timestamp(self, message_digest: bytes, md_algorithm: str) -> Any:
            self.token = await asyncio.to_thread(request_token, message_digest, wait=wait)
            return self.token

    service = Service()
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".pdf", delete=False) as handle:
        stamped = Path(handle.name)
        try:
            with path.open("rb") as source:
                writer = IncrementalPdfFileWriter(source)
                # The size is fixed, because an estimate would cost a second request.
                PdfTimeStamper(service, field_name=STAMP_FIELD).timestamp_pdf(
                    writer, "sha256", bytes_reserved=32 * 1024, output=handle
                )
        except BaseException as exc:
            handle.close()
            stamped.unlink(missing_ok=True)
            if isinstance(exc, StampError) or not isinstance(exc, Exception):
                raise
            raise StampError(type(exc).__name__) from exc
    shutil.copymode(path, stamped)
    stamped.replace(path)
    return token_time(service.token)


def archive_in_place(path: Path, *, wait: float) -> tuple[bool, str]:
    """Replace an ordinary PDF by its PDF/A version with a time stamp. Never raises, never leaves a half-written file.

    Returns whether the file is PDF/A now, and a short text for the processing log.
    """
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        candidate = Path(folder) / "archive.pdf"
        try:
            make_archive_pdf(path, candidate)
        except ArchiveError as exc:
            return False, f"Filed as an ordinary PDF: the document {exc}"
        if not settings.arrival_stamp_enabled:
            note = "Filed as PDF/A"
        else:
            note = _stamp_note(candidate, wait)
        shutil.copymode(path, candidate)
        shutil.move(candidate, path)
    return True, note


def _stamp_note(candidate: Path, wait: float) -> str:
    from app.utils.arrival_stamp import StampError

    try:
        stamped = add_time_stamp(candidate, wait=wait)
    except StampError as exc:
        return f"Filed as PDF/A without a time stamp inside: {exc}"
    return f"Filed as PDF/A with a time stamp of {stamped:%Y-%m-%d %H:%M:%S} UTC"


def enabled() -> bool:
    """Whether filed copies are turned into PDF/A."""
    return settings.archive_pdf_enabled is True
