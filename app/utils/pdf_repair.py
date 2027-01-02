"""One-shot repair of unreadable PDFs before they are marked as invalid (#1349).

The repair runs local tools in subprocesses sharing a single deadline.

1. ``pikepdf`` (qpdf) with recovery: rebuilds a broken xref table or trailer.
2. Ghostscript ``pdfwrite``: re-renders the document into a new PDF and
   copes with many truncated or damaged content streams.
3. ``pdf_rebuild_worker``: when the end of the file with the page tree is lost
   (a download or mail that broke off), collects the pages that are still there
   and gives them a new page tree. The result may have fewer pages.
4. Optional (``PDF_RASTERIZE_FALLBACK_ENABLED``): Poppler renders every page
   that is still readable to an image, and the images become a new PDF. That
   PDF has no text layer, so the normal OCR step reads it afterwards. This
   saves the content of badly damaged scans at the cost of an OCR run.

A repaired file only counts when pypdf can open it and it has at least one
page. Nothing here calls an AI provider.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)

REPAIR_TIMEOUT_SECONDS = 120
RASTERIZE_DPI = 200
RASTERIZE_MAX_PAGES = 200
_BASE64_CHUNK_SIZE = 64 * 1024

_REBUILD_SCRIPT = str(Path(__file__).with_name("pdf_rebuild_worker.py"))
#: Exit code of the qpdf step for an intact file whose page list is empty.
_NO_PAGES_EXIT_CODE = 3

_PIKEPDF_REPAIR_SCRIPT = (
    "import pikepdf, sys; "
    "pdf = pikepdf.Pdf.open(sys.argv[1], attempt_recovery=True); "
    "pdf.save(sys.argv[2]); "
    "sys.exit(0 if len(pdf.pages) else %d)" % _NO_PAGES_EXIT_CODE
)

_IMAGES_TO_PDF_SCRIPT = (
    "import sys; from PIL import Image; "
    "paths = sys.argv[2:]; "
    "imgs = [Image.open(p).convert('RGB') for p in paths]; "
    "imgs[0].save(sys.argv[1], save_all=True, append_images=imgs[1:], resolution=float(%d))" % RASTERIZE_DPI
)


@dataclass(frozen=True)
class PdfRepair:
    """How a PDF was repaired, and whether pages are missing from the result."""

    method: str
    pages: int | None = None
    expected: int | None = None

    @property
    def incomplete(self) -> bool:
        """The end of the file is lost, so the document is not complete even when no page count is known."""
        return self.method == "rebuild"

    @property
    def detail(self) -> str:
        """Return the code for the processing log; :func:`rescued_pages` reads the numbers back."""
        if not self.incomplete:
            return f"repaired_{self.method}"
        return f"repaired_{self.method}:{self.pages or 0}/{self.expected or 0}"


class PdfWithoutPagesError(Exception):
    """The PDF is intact but has no page, so there is nothing to repair."""


def rescued_pages(detail: str | None) -> tuple[int | None, int | None]:
    """Return the rescued and the former page count from a log detail; None for what is not known."""
    match = re.fullmatch(r"repaired_rebuild:(\d+)/(\d+)", detail or "")
    return (int(match[1]) or None, int(match[2]) or None) if match else (None, None)


# First character that ends the payload, and the only endings that are accepted: padding (also too much of it),
# then at most the closing MIME boundary of the message part. A second payload never matches.
_BASE64_END = re.compile(rb"[=-]")
_BASE64_ENDING = re.compile(rb"=*(?:--[A-Za-z0-9'()+_,./:?=-]{1,78}--)?")
_MAX_BASE64_ENDING = 128
_PDF_END_WINDOW = 2048


def decode_base64_pdf(path: str) -> bool:
    """Atomically replace a base64 working copy after decoding it and checking the PDF header."""
    candidate: str | None = None
    try:
        with (
            open(path, "rb") as source,
            tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False) as decoded,
        ):
            candidate = decoded.name
            tail = b""
            ending = b""
            while chunk := source.read(_BASE64_CHUNK_SIZE):
                chunk = chunk.translate(None, b" \t\r\n\v\f")
                if not ending and (end := _BASE64_END.search(chunk)):
                    # Everything from the first padding or dash on must be a harmless ending.
                    chunk, ending = chunk[: end.start()], chunk[end.start() :]
                elif ending:
                    chunk, ending = b"", ending + chunk
                if len(ending) > _MAX_BASE64_ENDING:
                    return False
                tail += chunk
                split = len(tail) // 4 * 4
                decoded.write(base64.b64decode(tail[:split], validate=True))
                tail = tail[split:]
            padding = b"=" * (-len(tail) % 4)
            if not _BASE64_ENDING.fullmatch(ending):
                return False
            decoded.write(base64.b64decode(tail + padding, validate=True))
            if ending != padding:
                # Some mail programs add padding or leave the closing MIME boundary behind. Without exact
                # padding, only the end marker of the PDF shows that nothing was cut off.
                decoded.seek(max(decoded.tell() - _PDF_END_WINDOW, 0))
                if b"%%EOF" not in decoded.read():
                    return False
            decoded.seek(0)
            if decoded.read(5) != b"%PDF-":
                return False
        os.replace(candidate, path)
        candidate = None
        return True
    except (binascii.Error, OSError):
        return False
    finally:
        if candidate:
            try:
                os.unlink(candidate)
            except OSError as exc:
                logger.warning("Could not remove temporary base64 repair file (%s)", type(exc).__name__)


def run_pdf_tool(
    cmd: list[str], timeout: float, *, env: dict[str, str] | None = None, capture: bool = False
) -> subprocess.CompletedProcess[bytes]:
    """Run a local PDF utility without a shell or logging document data."""
    return subprocess.run(  # noqa: S603
        cmd,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=timeout,
        env=env,
    )


def _run(cmd: list[str], timeout: float) -> bool:
    """Run *cmd* without a shell; return True on exit code 0."""
    try:
        result = run_pdf_tool(cmd, timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("PDF repair step %s did not finish: %s", os.path.basename(cmd[0]), type(exc).__name__)
        return False
    return result.returncode == 0


def is_readable_pdf(path: str) -> bool:
    """Return True when pypdf can open *path* and it has at least one page."""
    from pypdf.errors import PyPdfError

    from app.utils.pdf_security import open_pdf_reader

    try:
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            return False
        with open(path, "rb") as fh:
            reader = open_pdf_reader(fh)
            if len(reader.pages) == 0:
                return False
            reader.pages[0]
        return True
    except PyPdfError:
        return False
    except Exception:  # noqa: BLE001 - any parser failure means "not readable"
        return False


def _repair_with_pikepdf(src: str, dst: str, timeout: float) -> bool:
    """Raise :class:`PdfWithoutPagesError` when qpdf reads the file without trouble but finds no page."""
    try:
        code = run_pdf_tool([sys.executable, "-c", _PIKEPDF_REPAIR_SCRIPT, src, dst], timeout).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("PDF repair with qpdf did not finish: %s", type(exc).__name__)
        return False
    if code == _NO_PAGES_EXIT_CODE:
        raise PdfWithoutPagesError
    return code == 0


def _rebuild_pages(src: str, dst: str, timeout: float) -> PdfRepair | None:
    """Save the surviving pages of a file that broke off. The child process gets no settings or credentials."""
    env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}
    try:
        result = run_pdf_tool([sys.executable, "-I", _REBUILD_SCRIPT, src, dst], timeout, env=env, capture=True)
        if result.returncode != 0:
            return None
        counts = json.loads(result.stdout)
        return PdfRepair("rebuild", int(counts["pages"]), counts["expected"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        logger.info("Rebuilding the pages of a PDF did not finish: %s", type(exc).__name__)
        return None


def _repair_with_ghostscript(src: str, dst: str, timeout: float) -> bool:
    # Otherwise a missing page tree can emit a blank page and a successful exit code.
    cmd = ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-dPDFSTOPONERROR", "-sDEVICE=pdfwrite", "-o", dst, src]  # noqa: S607
    return _run(cmd, timeout)


def _rasterize(src: str, dst: str, timeout: float, work_dir: str) -> bool:
    deadline = time.monotonic() + timeout
    prefix = os.path.join(work_dir, "page")
    pdftoppm = ["pdftoppm", "-r", str(RASTERIZE_DPI), "-l", str(RASTERIZE_MAX_PAGES), "-png", src, prefix]  # noqa: S607
    # pdftoppm exits non-zero on damaged files even when it rendered pages, so
    # judge it by the images it wrote.
    _run(pdftoppm, timeout)
    pages = sorted(
        os.path.join(work_dir, name)
        for name in os.listdir(work_dir)
        if name.startswith("page") and name.endswith(".png")
    )
    if not pages:
        return False
    left = deadline - time.monotonic()
    return left > 0 and _run([sys.executable, "-c", _IMAGES_TO_PDF_SCRIPT, dst, *pages], left)


def repair_pdf(path: str, timeout: float = REPAIR_TIMEOUT_SECONDS) -> PdfRepair | None:
    """Try to repair the PDF at *path* in place, once.

    Returns what worked (``"pikepdf"``, ``"ghostscript"``, ``"rebuild"`` or
    ``"rasterize"``), or ``None`` when no method produced a readable PDF. On
    failure *path* is left untouched. Raises :class:`PdfWithoutPagesError` for
    an intact PDF without pages; Ghostscript would turn it into a blank page.
    """
    if not getattr(settings, "pdf_repair_enabled", True):
        return None

    deadline = time.monotonic() + timeout
    methods = [("pikepdf", _repair_with_pikepdf), ("ghostscript", _repair_with_ghostscript)]
    # Work next to the file so the final os.replace stays on one filesystem.
    parent = os.path.dirname(os.path.abspath(path))
    with tempfile.TemporaryDirectory(prefix=".pdf-repair-", dir=parent) as work_dir:
        for name, method in methods:
            candidate = os.path.join(work_dir, f"repaired-{name}.pdf")
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            if method(path, candidate, left) and is_readable_pdf(candidate):
                os.replace(candidate, path)
                return PdfRepair(name)
        candidate = os.path.join(work_dir, "repaired-rebuild.pdf")
        left = deadline - time.monotonic()
        rebuilt = _rebuild_pages(path, candidate, left) if left > 0 else None
        if rebuilt and is_readable_pdf(candidate):
            os.replace(candidate, path)
            return rebuilt
        if getattr(settings, "pdf_rasterize_fallback_enabled", False) is True:
            pages_dir = os.path.join(work_dir, "pages")
            os.mkdir(pages_dir)
            candidate = os.path.join(work_dir, "repaired-rasterize.pdf")
            left = deadline - time.monotonic()
            if left > 0 and _rasterize(path, candidate, left, pages_dir) and is_readable_pdf(candidate):
                os.replace(candidate, path)
                return PdfRepair("rasterize")
    return None
