"""Turn the filed copy of a document into PDF/A with a time stamp inside.

The conversion must not change what a person sees or copies. Most files only miss the formal parts of PDF/A and perhaps
a standard font; those are added without touching the text. The others go through Ghostscript, which writes the text
anew and often splits or joins words. Either way the result only replaces the ordinary copy when no violation of PDF/A
is found, it looks the same, and it gives the same words with the same spaces. Otherwise the document is filed as before.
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


#: The fonts every PDF reader must know, so old files do not contain them. The free fonts have the same widths. They come
#: with Ghostscript.
_FONT_FOLDER = Path("/usr/share/fonts/type1/urw-base35")
_STANDARD_FONTS = {
    "Helvetica": "NimbusSans-Regular",
    "Helvetica-Bold": "NimbusSans-Bold",
    "Helvetica-Oblique": "NimbusSans-Italic",
    "Helvetica-BoldOblique": "NimbusSans-BoldItalic",
    "Times-Roman": "NimbusRoman-Regular",
    "Times-Bold": "NimbusRoman-Bold",
    "Times-Italic": "NimbusRoman-Italic",
    "Times-BoldItalic": "NimbusRoman-BoldItalic",
    "Courier": "NimbusMonoPS-Regular",
    "Courier-Bold": "NimbusMonoPS-Bold",
    "Courier-Oblique": "NimbusMonoPS-Italic",
    "Courier-BoldOblique": "NimbusMonoPS-BoldItalic",
}


class _NoPen:
    """Takes the outline of a letter and drops it: fontTools knows the width of a letter only after drawing it."""

    def __getattr__(self, _name: str) -> Any:
        return lambda *_points: None


class ArchiveError(Exception):
    """The document stays an ordinary PDF. The text is a short reason without contents of the document."""


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 1:
        raise ArchiveError("took too long")
    return left


def _embed_standard_font(pdf: Any, font: Any) -> None:
    """Put the free twin of a standard font such as Helvetica into the PDF, if *font* lacks its font file."""
    import pikepdf
    from fontTools import agl
    from fontTools.encodings.StandardEncoding import StandardEncoding
    from fontTools.t1Lib import T1Font, findEncryptedChunks

    name = str(font.get("/BaseFont", "")).lstrip("/")
    descriptor = font.get("/FontDescriptor")
    if font.get("/Subtype") != "/Type1" or name not in _STANDARD_FONTS:
        return
    if descriptor is not None and any(key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3")):
        return
    path = _FONT_FOLDER / f"{_STANDARD_FONTS[name]}.t1"
    if not path.is_file():
        return
    encoding = font.get("/Encoding")
    if descriptor is None and encoding not in (None, "/WinAnsiEncoding"):
        return
    twin = T1Font(str(path))
    # The parts of a Type 1 font: readable head, encrypted outlines, zeros at the end.
    parts = {True: b"", False: b""}
    tail = b""
    for encrypted, chunk in findEncryptedChunks(twin.data):
        if encrypted:
            parts[True] += chunk
        elif parts[True]:
            tail += chunk
        else:
            parts[False] += chunk
    file = pdf.make_stream(parts[False] + parts[True] + tail)
    file.Length1, file.Length2, file.Length3 = len(parts[False]), len(parts[True]), len(tail)
    if descriptor is None:
        glyphs = twin.getGlyphSet()
        names = list(StandardEncoding)
        if encoding is not None:
            names = [agl.UV2AGL.get(ord(bytes([code]).decode("cp1252", "replace")), ".notdef") for code in range(256)]
            names[0xA0], names[0xAD] = "space", "hyphen"
        widths = []
        for code in range(32, 256):
            glyph = glyphs[names[code]] if names[code] in glyphs else glyphs[".notdef"]
            glyph.draw(_NoPen())
            widths.append(round(glyph.width))
        font.FirstChar, font.LastChar, font.Widths = 32, 255, widths
        info = twin.font
        descriptor = pikepdf.Dictionary(
            Type=pikepdf.Name.FontDescriptor,
            FontName=font.BaseFont,
            Flags=32 | (1 if name.startswith("Courier") else 0) | (2 if name.startswith("Times") else 0),
            FontBBox=[round(value) for value in info["FontBBox"]],
            ItalicAngle=round(info["FontInfo"]["ItalicAngle"]),
            Ascent=750,
            Descent=-250,
            CapHeight=700,
            StemV=140 if "Bold" in name else 80,
        )
        font.FontDescriptor = pdf.make_indirect(descriptor)
    font.FontDescriptor.FontFile = file


def _drop_extras(item: Any) -> None:
    """Remove entries that neither show nor say anything, but keep a file from being PDF/A or from being checked."""
    kind = item.get("/Type")
    if kind == "/Page":
        # How a slide show changes pages, and private notes of the program that made the file.
        extras = [key for key in item.keys() if key in ("/Trans", "/PieceInfo") or key.startswith("/AAPL:")]
    elif kind == "/FontDescriptor":
        extras = ["/CIDSet"]
        for key in ("/FontFile", "/FontFile2", "/FontFile3"):
            if key in item and "/Metadata" in item[key]:
                del item[key]["/Metadata"]
    elif item.get("/ImageMask"):
        extras = ["/BlackIs1"]  # belongs to the settings of the compression, has no meaning here
    else:
        return
    for key in extras:
        if key in item:
            del item[key]


def _add_formal_parts(source: Path, target: Path) -> bool:
    """Add what *source* lacks to be PDF/A. The text and the pictures stay byte for byte."""
    import pikepdf
    from pikepdf import pdfa

    try:
        with pikepdf.open(source, conversion_mode="explicit") as pdf:
            # Which page opens first is a wish of the author, not a part of the document. PDF/A checks reject it.
            for key in ("/OpenAction", "/ViewerPreferences"):
                if key in pdf.Root:
                    del pdf.Root[key]
            for item in list(pdf.objects):
                if isinstance(item, pikepdf.Dictionary | pikepdf.Stream):
                    _drop_extras(item)
                    if item.get("/Type") == "/Font":
                        _embed_standard_font(pdf, item)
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
    spaces in its own way. Poppler also guesses the order of columns from tiny distances, so only its words count. The
    order must be the same in PDFium.
    """
    import pypdfium2
    from PIL import ImageChops, ImageFilter

    pages = [[sorted(page) for page in _poppler_text(path, deadline)] for path in (before, after)]
    if pages[0] != pages[1]:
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
