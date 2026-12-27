#!/usr/bin/env python3
"""OCR provider abstraction layer for DocuElevate.

This module provides a pluggable abstraction for various OCR engines, allowing
the platform to work with Azure Document Intelligence, Tesseract, EasyOCR,
Mistral OCR, Google Cloud Document AI, and AWS Textract without being locked to
a single vendor.

Provider selection is controlled by the ``OCR_PROVIDERS`` environment variable
(comma-separated list, e.g. ``azure,tesseract``).  When multiple providers are
specified, all enabled providers run in parallel and the results are
cross-checked by the configured AI model to produce the best final output.

**Searchable PDF support by provider**:

+---------------------+---------------------------+-----------------------------+
| Provider            | Embeds text layer in PDF? | Notes                       |
+=====================+===========================+=============================+
| azure               | Yes                       | Returns PDF/A with text     |
|                     |                           | layer from Document         |
|                     |                           | Intelligence.               |
+---------------------+---------------------------+-----------------------------+
| tesseract           | No (text only)            | Falls back to               |
|                     |                           | ``embed_text_layer``.       |
+---------------------+---------------------------+-----------------------------+
| easyocr             | No (text only)            | Falls back to               |
|                     |                           | ``embed_text_layer``.       |
+---------------------+---------------------------+-----------------------------+
| rapidocr            | No (text only)            | Falls back to               |
|                     |                           | ``embed_text_layer``.       |
+---------------------+---------------------------+-----------------------------+
| mistral             | No (text only)            | Falls back to               |
|                     |                           | ``embed_text_layer``.       |
+---------------------+---------------------------+-----------------------------+
| google_docai        | No (text only)            | Falls back to               |
|                     |                           | ``embed_text_layer``.       |
+---------------------+---------------------------+-----------------------------+
| aws_textract        | No (text only)            | Falls back to               |
|                     |                           | ``embed_text_layer``.       |
+---------------------+---------------------------+-----------------------------+

Providers that do **not** embed a text layer return ``searchable_pdf_path=None``
in their :class:`OCRResult`.  The :func:`embed_text_layer` helper can be used
as a post-processing step to add a searchable text layer via ``ocrmypdf``
(which uses Tesseract for layout analysis and text positioning).
"""

import logging
import math
import os
import re
import shutil
import subprocess
import time
from abc import ABC, abstractmethod
from contextlib import closing
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Optional, Tuple

if TYPE_CHECKING:
    from app.utils.scan_archive import ScanArchive

from PIL import Image, ImageChops

from app.config import settings
from app.utils.pdf_security import PAGE_TOO_LARGE_MESSAGE
from app.utils.processing_budget import remaining_time
from app.utils.provider_limits import (
    ProviderRateLimited,
    acquire,
    record_cooldown,
    release,
    retry_after_from_exception,
)

logger = logging.getLogger(__name__)


#: Upper bound for one rendered page. 300 DPI A4 is about 8.7 million pixels;
#: posters and large drawings are rendered at a lower DPI to stay below this,
#: well under Pillow's decompression-bomb limit (about 179 million pixels).
MAX_RENDER_PIXELS = 50_000_000

#: Longest side of an image that Tesseract accepts.
TESSERACT_MAX_SIDE = 32_767

#: A page beyond ``TESSERACT_MAX_SIDE`` is read in strips of at most this length ...
STRIP_LENGTH = 8_000

#: ... and each cut is made at the emptiest place within this last part of the strip.
STRIP_CUT_WINDOW = 2_000

_PAGE_SIZE_RE = re.compile(r"([\d.]+)\s*x\s*([\d.]+)\s*pts")


class UnreadablePdfError(ValueError):
    """Raised when Poppler finds no page to render in a PDF."""


class PageTooLargeError(ValueError):
    """Raised when a page is too large to be rendered or read. Trying again gives the same result."""

    def __init__(self) -> None:
        """Use the one message that the scheduled reprocess job recognises."""
        super().__init__(PAGE_TOO_LARGE_MESSAGE)


def _emptiest_line(window: Image.Image) -> int:
    """Return the row of *window* that is best suited for a cut.

    That is the middle of the tallest block of rows with the least change from left to right:
    the gap between two paragraphs, or between two lines of text.
    """
    grey = window.convert("L")
    change = ImageChops.difference(grey.crop((1, 0, *grey.size)), grey.crop((0, 0, grey.width - 1, grey.height)))
    # Mode "F" keeps the average exact; whole numbers would round a few letters down to "empty".
    rows = change.convert("F").resize((1, grey.height), Image.Resampling.BOX)
    levels = memoryview(rows.tobytes()).cast("f").tolist()
    lowest = min(levels)
    best_start = best_length = start = 0
    for row, level in enumerate([*levels, float("inf")]):
        if level > lowest:
            if row - start > best_length:
                best_start, best_length = start, row - start
            start = row + 1
    return best_start + best_length // 2


def _page_strips(page: Any) -> Iterator[Any]:
    """Yield *page* itself, or its parts in reading order when Tesseract refuses an image that long.

    The parts do not overlap: each cut lies in the gap between two lines of text where there is one,
    so no line is lost or read twice. A page that is too wide is cut from left to right in the same way.
    """
    if not isinstance(page, Image.Image) or max(page.size) <= TESSERACT_MAX_SIDE:
        yield page
        return
    tall = page.height >= page.width
    length = page.height if tall else page.width

    def part(start: int, end: int) -> Image.Image:
        return page.crop((0, start, page.width, end) if tall else (start, 0, end, page.height))

    start = 0
    while start < length:
        end = min(start + STRIP_LENGTH, length)
        if end < length:
            window_start = end - STRIP_CUT_WINDOW
            window = part(window_start, end)
            if not tall:
                window = window.transpose(Image.Transpose.TRANSPOSE)
            end = window_start + max(1, _emptiest_line(window))
        with part(start, end) as strip:
            yield strip
        start = end


def _render_dpi(file_path: str, page_number: int, dpi: int) -> int:
    """Return *dpi*, lowered so the rendered page stays within ``MAX_RENDER_PIXELS``.

    Any failure to read the page size keeps the requested DPI; rendering then
    reports the real problem.
    """
    try:
        from pdf2image import pdfinfo_from_path

        info = pdfinfo_from_path(file_path, first_page=page_number, last_page=page_number, timeout=30)
        size = next((str(v) for k, v in info.items() if k.startswith("Page") and k.endswith("size")), "")
        match = _PAGE_SIZE_RE.search(size)
        if not match:
            return dpi
        width_in, height_in = float(match.group(1)) / 72, float(match.group(2)) / 72
    except Exception:
        return dpi
    pixels = width_in * height_in * dpi * dpi
    if pixels <= MAX_RENDER_PIXELS:
        return dpi
    reduced = max(36, int(dpi * (MAX_RENDER_PIXELS / pixels) ** 0.5))
    logger.info(
        "Rendering page %s at %s DPI instead of %s: the page measures %.0f x %.0f inches",
        page_number,
        reduced,
        dpi,
        width_in,
        height_in,
    )
    return reduced


def _iter_pdf_pages(convert_from_path: Callable[..., List[Any]], file_path: str, *, dpi: int) -> Iterator[Any]:
    """Yield one rendered PDF page at a time and release it after use.

    ``pdf2image.convert_from_path`` otherwise returns every rendered page in a
    list. Rendering a large scanned PDF at 300 DPI can therefore expand a
    bounded upload into many gigabytes of resident memory. Oversized pages are
    rendered at a lower DPI (see ``MAX_RENDER_PIXELS``).

    Raises:
        UnreadablePdfError: Poppler cannot count any page in the file.
        PageTooLargeError: A page is too large even at the lowest DPI.
    """
    page_number = 1
    while True:
        try:
            page_images = convert_from_path(
                file_path,
                dpi=_render_dpi(file_path, page_number, dpi),
                first_page=page_number,
                last_page=page_number,
            )
        except Image.DecompressionBombError as exc:
            raise PageTooLargeError() from exc
        except Exception as exc:
            if page_number == 1 and type(exc).__name__ == "PDFPageCountError":
                raise UnreadablePdfError(
                    "The PDF contains no readable page. It is empty or damaged; upload the complete file again."
                ) from exc
            raise
        if not page_images:
            return

        try:
            yield page_images[0]
        finally:
            for page_image in page_images:
                close = getattr(page_image, "close", None)
                if close is not None:
                    close()

        page_number += 1


def run_scan_ocrmypdf(
    input_pdf_path: str,
    output_pdf_path: str,
    *,
    language: str,
    scan_pages: list[int],
    timeout: float,
    recognize: bool = False,
    auto_rotate: bool = True,
) -> list[int]:
    """Straighten and turn scanned pages and report the actual zero-based turns.

    The pages are straightened first, so that OCRmyPDF only has to turn them and
    add text. It then keeps the scanned images as they are.
    """
    from app.utils.scan_deskew import straighten_pages  # noqa: PLC0415

    executable = shutil.which("ocrmypdf")
    if not executable:
        raise FileNotFoundError("ocrmypdf")
    deadline = time.monotonic() + timeout
    straight = f"{output_pdf_path}.straight.pdf"
    try:
        if straighten_pages(input_pdf_path, straight, language=language, scan_pages=scan_pages, timeout=timeout):
            input_pdf_path = straight
        return _turn_and_recognize(
            executable,
            input_pdf_path,
            output_pdf_path,
            language=language,
            scan_pages=scan_pages,
            timeout=math.ceil(remaining_time(deadline)),
            recognize=recognize,
            auto_rotate=auto_rotate,
        )
    finally:
        if os.path.exists(straight):
            os.remove(straight)


def _turn_and_recognize(
    executable: str,
    input_pdf_path: str,
    output_pdf_path: str,
    *,
    language: str,
    scan_pages: list[int],
    timeout: float,
    recognize: bool,
    auto_rotate: bool,
) -> list[int]:
    """Run OCRmyPDF without any option that would replace the scanned images."""
    cmd = [
        executable,
        "--skip-text",
        "--pages",
        ",".join(str(index + 1) for index in scan_pages),
        *(("--rotate-pages", "--rotate-pages-threshold", "8") if auto_rotate else ()),
        "--output-type",
        "pdf",
        "--optimize",
        "0",
        "--jobs",
        "1",
        "-l",
        language,
    ]
    if not recognize:
        # OCRmyPDF 17 keeps a separate non-OCR timeout for the orientation.
        cmd.extend(["--tesseract-timeout", "0"])
    cmd.extend([input_pdf_path, output_pdf_path])
    proc = subprocess.run(  # noqa: S603
        cmd,
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    # A page may have been turned before, so /Rotate alone does not tell what changed.
    turns = re.findall(r"^\s*(\d+) .*?page is facing .*?will rotate", proc.stderr or "", re.MULTILINE)
    return [int(number) - 1 for number in turns if int(number) - 1 in scan_pages]


def embed_text_layer(
    input_pdf_path: str,
    output_pdf_path: str,
    *,
    language: str = "eng",
    scan_pages: list[int] | None = None,
    timeout: float | None = None,
    rotated_pages: list[int] | None = None,
    auto_rotate: bool = True,
) -> bool:
    """Embed a searchable text layer into a PDF using ``ocrmypdf``.

    This function is used as a post-processing step for OCR providers that
    return plain text only (Tesseract, EasyOCR, Mistral, Google DocAI, AWS
    Textract).  It calls ``ocrmypdf --skip-text`` which runs Tesseract under
    the hood to detect text regions and embed an invisible text layer that
    makes the PDF content selectable and searchable in PDF viewers.

    Pages that already contain embedded text (e.g. from Azure Document
    Intelligence) are skipped automatically by ``--skip-text``.

    Args:
        input_pdf_path: Absolute path to the source PDF file.
        output_pdf_path: Absolute path where the searchable PDF is written.
            If equal to *input_pdf_path* the file is overwritten in-place.
        language: Tesseract language code(s) passed to ``ocrmypdf`` via
            ``-l``.  Defaults to ``"eng"``.  Use ``+``-separated codes for
            multi-language documents, e.g. ``"eng+deu"``.
        scan_pages: Image-only page indices for a combined geometry and recognition pass.
        timeout: Maximum run time for OCRmyPDF in seconds. Defaults to 10 seconds
            per page, at least 10 and at most 30 minutes.
        rotated_pages: Optional output list for turns made in a combined pass.
        auto_rotate: Let the combined pass turn pages that seem to lie on their side.

    Returns:
        ``True`` when a searchable PDF was written successfully, ``False``
        when ``ocrmypdf`` is not available or the process fails (a warning is
        logged in the latter case so callers can degrade gracefully).

    Raises:
        FileNotFoundError: If *input_pdf_path* does not exist.
    """
    if not os.path.exists(input_pdf_path):
        raise FileNotFoundError(f"embed_text_layer: input file not found: {input_pdf_path}")

    if timeout is None:
        from app.utils.tribe_usage import count_pages  # noqa: PLC0415

        timeout = min(1800, max(600, 10 * count_pages(input_pdf_path)))

    if scan_pages:
        # The clean-up caller owns its temporary output and deadline. Propagate
        # failures so it can continue with the original and normal provider.
        turned = run_scan_ocrmypdf(
            input_pdf_path,
            output_pdf_path,
            language=language,
            scan_pages=scan_pages,
            timeout=timeout,
            recognize=True,
            **({} if auto_rotate else {"auto_rotate": False}),
        )
        if rotated_pages is not None:
            rotated_pages.extend(turned)
        return True

    ocrmypdf_bin = shutil.which("ocrmypdf")
    if ocrmypdf_bin is None:
        logger.warning(
            "ocrmypdf not found on PATH – skipping text-layer embedding. "
            "Install ocrmypdf (and tesseract-ocr) to enable searchable PDF output."
        )
        return False

    # Ensure Tesseract language data is present before invoking ocrmypdf.
    # ocrmypdf uses Tesseract internally regardless of which OCR provider is
    # active, so we must guarantee the tessdata files exist here.
    from app.utils.ocr_language_manager import ensure_tesseract_languages  # noqa: PLC0415

    missing_langs = ensure_tesseract_languages(language)
    if missing_langs:
        logger.warning(
            "[embed_text_layer] Missing Tesseract language data for: %s – "
            "text-layer embedding may fail or produce degraded results.",
            ", ".join(missing_langs),
        )

    in_place = input_pdf_path == output_pdf_path
    if in_place:
        import tempfile

        tmp_fd, tmp_path = tempfile.mkstemp(suffix=".pdf", dir=os.path.dirname(input_pdf_path))
        os.close(tmp_fd)
        final_output = tmp_path
    else:
        final_output = output_pdf_path

    cmd = [
        ocrmypdf_bin,
        "--skip-text",  # skip pages that already have a text layer (e.g. Azure output)
        "--quiet",  # suppress progress output; errors still appear on stderr
        "--output-type",  # keep the scan as it is instead of rewriting it as PDF/A
        "pdf",
        "--optimize",
        "0",
        "--jobs",  # several workers share the cores and memory of one machine
        "2",
        "-l",
        language,
        input_pdf_path,
        final_output,
    ]

    logger.info(f"[embed_text_layer] Running: {' '.join(cmd)}")

    # Security note: shell=False (the default) is used so no shell interpolation occurs.
    # ocrmypdf_bin is resolved via shutil.which() (trusted system PATH).
    # input_pdf_path / final_output are internal workdir paths, not raw user input.
    try:
        proc = subprocess.run(  # noqa: S603
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
    except subprocess.TimeoutExpired:
        logger.warning("[embed_text_layer] ocrmypdf timed out after %s s; skipping text-layer embedding", timeout)
        if in_place and os.path.exists(final_output):
            os.remove(final_output)
        return False

    if proc.returncode != 0:
        stderr_snippet = proc.stderr.strip()[:500]
        logger.warning(
            f"[embed_text_layer] ocrmypdf exited with code {proc.returncode}; "
            f"skipping text-layer embedding. stderr: {stderr_snippet}"
        )
        if in_place and os.path.exists(final_output):
            os.remove(final_output)
        return False

    if in_place:
        # Atomically replace the original file with the processed output.
        os.replace(final_output, input_pdf_path)

    logger.info(f"[embed_text_layer] Searchable PDF written to {output_pdf_path}")
    return True


class OCRResult:
    """Container for a single OCR provider's output.

    Attributes:
        provider: Name of the OCR provider (e.g. ``"azure"``, ``"tesseract"``).
        text: The extracted plain text.
        searchable_pdf_path: Optional path to a searchable PDF produced by the
            provider.  ``None`` when the provider does not produce PDFs.
        rotation_data: Optional dict mapping page indices to detected rotation
            angles (same format used by the Azure task).
        metadata: Provider-specific metadata dict (e.g. confidence scores).
    """

    def __init__(
        self,
        provider: str,
        text: str,
        searchable_pdf_path: Optional[str] = None,
        rotation_data: Optional[Dict[int, float]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.provider = provider
        self.text = text
        self.searchable_pdf_path = searchable_pdf_path
        self.rotation_data = rotation_data or {}
        self.metadata = metadata or {}

    def __repr__(self) -> str:
        return (
            f"OCRResult(provider={self.provider!r}, "
            f"chars={len(self.text)}, "
            f"has_pdf={self.searchable_pdf_path is not None})"
        )


# ---------------------------------------------------------------------------
# Multi-language support
# ---------------------------------------------------------------------------

#: Canonical list of supported OCR languages for pipeline configuration.
#: Keys are display names; values are Tesseract language code(s).
#: Tesseract codes are used as the canonical format because they are the most
#: widely applicable across self-hosted providers (Tesseract + ocrmypdf).
#: "auto" falls back to the global ``tesseract_language`` / ``easyocr_languages``
#: settings (i.e. no per-call override).
OCR_LANGUAGES: Dict[str, str] = {
    "Auto (use system default)": "auto",
    "Arabic": "ara",
    "Chinese (Simplified)": "chi_sim",
    "Chinese (Traditional)": "chi_tra",
    "Czech": "ces",
    "Danish": "dan",
    "Dutch": "nld",
    "English": "eng",
    "Finnish": "fin",
    "French": "fra",
    "German": "deu",
    "Greek": "ell",
    "Hebrew": "heb",
    "Hindi": "hin",
    "Hungarian": "hun",
    "Italian": "ita",
    "Japanese": "jpn",
    "Korean": "kor",
    "Norwegian": "nor",
    "Polish": "pol",
    "Portuguese": "por",
    "Romanian": "ron",
    "Russian": "rus",
    "Spanish": "spa",
    "Swedish": "swe",
    "Thai": "tha",
    "Turkish": "tur",
    "Ukrainian": "ukr",
    "Vietnamese": "vie",
}

#: Mapping from Tesseract language codes to EasyOCR language codes.
#: Used when ``TesseractOCRProvider``-style codes are specified but EasyOCR is
#: the active provider.  Codes not present in this map are passed through as-is
#: (EasyOCR accepts its own ISO 639-1 codes such as ``"en"`` or ``"de"``).
TESSERACT_TO_EASYOCR: Dict[str, str] = {
    "ara": "ar",
    "ces": "cs",
    "chi_sim": "ch_sim",
    "chi_tra": "ch_tra",
    "dan": "da",
    "deu": "de",
    "ell": "el",
    "eng": "en",
    "fin": "fi",
    "fra": "fr",
    "heb": "he",
    "hin": "hi",
    "hun": "hu",
    "ita": "it",
    "jpn": "ja",
    "kor": "ko",
    "nld": "nl",
    "nor": "no",
    "pol": "pl",
    "por": "pt",
    "ron": "ro",
    "rus": "ru",
    "spa": "es",
    "swe": "sv",
    "tha": "th",
    "tur": "tr",
    "ukr": "uk",
    "vie": "vi",
}


def _tesseract_codes_to_easyocr(tesseract_lang: str) -> List[str]:
    """Convert a Tesseract language string (e.g. ``"eng+deu"``) to a list of
    EasyOCR language codes (e.g. ``["en", "de"]``).

    Unknown codes are passed through unchanged, so native EasyOCR codes such
    as ``"en"`` also work transparently.
    """
    codes = [part.strip() for part in tesseract_lang.split("+") if part.strip()]
    return [TESSERACT_TO_EASYOCR.get(code, code) for code in codes]


class OCRProvider(ABC):
    """Abstract base class for OCR providers.

    Concrete providers must implement :meth:`process`, which accepts a path to a
    PDF file and returns an :class:`OCRResult`.

    Subclasses should also set :attr:`name` to a short, stable identifier
    (e.g. ``"azure"``, ``"tesseract"``).
    """

    #: Short, stable identifier for this provider.  Must match the key used in
    #: :data:`_PROVIDER_MAP` and in the ``OCR_PROVIDERS`` setting.
    name: str = "unknown"

    #: Credentials of an account's own provider account (bring your own key). When set, the
    #: provider reads its credentials only from here and never falls back to the instance's.
    _overrides: Optional[Dict[str, Any]] = None

    def _setting(self, name: str) -> Any:
        """Return a credential or option, from the account's own credentials when it has them."""
        if self._overrides is not None:
            return self._overrides.get(name)
        return getattr(settings, name, None)

    @abstractmethod
    def process(self, file_path: str) -> OCRResult:
        """Run OCR on *file_path* and return an :class:`OCRResult`.

        Args:
            file_path: Absolute path to the input PDF file.

        Returns:
            An :class:`OCRResult` with the extracted text and optional
            searchable-PDF path.

        Raises:
            Exception: If OCR processing fails.
        """


# ---------------------------------------------------------------------------
# Provider implementations
# ---------------------------------------------------------------------------


class AzureOCRProvider(OCRProvider):
    """OCR via Azure Document Intelligence (the existing provider).

    Credentials are read from ``settings.azure_ai_key`` and
    ``settings.azure_endpoint`` (or from the account's own credentials).
    """

    name = "azure"

    def process(self, file_path: str) -> OCRResult:
        from app.utils.ai_consent import ensure_ai_allowed

        ensure_ai_allowed("Cloud OCR")

        from azure.ai.documentintelligence import DocumentIntelligenceClient
        from azure.ai.documentintelligence.models import AnalyzeOutputOption
        from azure.core.credentials import AzureKeyCredential

        if not self._setting("azure_ai_key"):
            raise ValueError("AZURE_AI_KEY must be set when using the Azure OCR provider.")
        if not self._setting("azure_endpoint"):
            raise ValueError("AZURE_ENDPOINT must be set when using the Azure OCR provider.")

        client = DocumentIntelligenceClient(
            endpoint=self._setting("azure_endpoint"),
            credential=AzureKeyCredential(self._setting("azure_ai_key")),
            **({"retry_total": 0} if getattr(settings, "provider_limits_enabled", False) else {}),
        )

        try:
            try:
                from pypdf import PdfReader

                page_count = len(PdfReader(file_path).pages)
            except Exception:
                page_count = 1
            lease = acquire(
                "azure_ocr",
                "prebuilt-read",
                credential=self._setting("azure_ai_key"),
                pages=max(1, page_count),
            )
            with open(file_path, "rb") as f:
                poller = client.begin_analyze_document("prebuilt-read", body=f, output=[AnalyzeOutputOption.PDF])
            result = poller.result()
            operation_id = poller.details["operation_id"]

            # Extract rotation data
            rotation_data: Dict[int, float] = {}
            if hasattr(result, "pages") and result.pages:
                for i, page in enumerate(result.pages):
                    if hasattr(page, "angle") and page.angle is not None and page.angle != 0:
                        rotation_data[i] = page.angle

            # Retrieve searchable PDF
            response = client.get_analyze_result_pdf(model_id=result.model_id, result_id=operation_id)
            searchable_pdf_path = file_path  # overwrite in place
            with open(searchable_pdf_path, "wb") as writer:
                writer.writelines(response)

            extracted_text = result.content if result.content else ""
            logger.info(f"[AzureOCR] Extracted {len(extracted_text)} chars from {os.path.basename(file_path)}")

            return OCRResult(
                provider="azure",
                text=extracted_text,
                searchable_pdf_path=searchable_pdf_path,
                rotation_data=rotation_data,
            )
        except Exception as exc:
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
            if status == 429:
                retry_after = retry_after_from_exception(exc)
                record_cooldown(
                    "azure_ocr",
                    "prebuilt-read",
                    credential=self._setting("azure_ai_key"),
                    retry_after=retry_after,
                )
                raise ProviderRateLimited("Azure OCR upstream rate limit", retry_after) from exc
            raise
        finally:
            release(locals().get("lease"))


class TesseractOCRProvider(OCRProvider):
    """OCR via Tesseract (self-hosted, open-source).

    Requires ``pytesseract`` and ``Pillow`` to be installed, plus the
    Tesseract binary on the system.

    Config knobs (from :class:`~app.config.Settings`):
    - ``tesseract_cmd`` – path to the ``tesseract`` binary (optional).
    - ``tesseract_language`` – Tesseract language code(s), e.g. ``"eng"`` or
      ``"eng+deu"`` (default: ``"eng"``).

    The optional *language* constructor argument overrides the global
    ``tesseract_language`` setting for this specific provider instance, enabling
    per-pipeline language configuration.
    """

    name = "tesseract"

    def __init__(self, language: Optional[str] = None) -> None:
        """Initialise the Tesseract provider.

        Args:
            language: Optional Tesseract language code(s) to use instead of the
                global ``tesseract_language`` setting (e.g. ``"eng+deu"``).
                Pass ``None`` or ``"auto"`` to use the global setting.
        """
        self._language_override: Optional[str] = language if language and language != "auto" else None

    def process(self, file_path: str, *, archive: Optional["ScanArchive"] = None) -> OCRResult:
        try:
            import pytesseract
            from pdf2image import convert_from_path
        except ImportError as exc:
            raise RuntimeError(
                "pytesseract and pdf2image are required for the Tesseract OCR provider. "
                "Install them with: pip install pytesseract pdf2image"
            ) from exc

        tesseract_cmd = getattr(settings, "tesseract_cmd", None)
        if tesseract_cmd:
            pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

        # pytesseract hands this environment to Tesseract. Several workers read pages side by side; with several
        # threads each, they stall on the shared cores (four pages took over 50 seconds instead of 1.5).
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")

        lang = self._language_override or getattr(settings, "tesseract_language", None) or "eng"

        # Ensure language data files are present; attempt download if missing.
        from app.utils.ocr_language_manager import ensure_tesseract_languages  # noqa: PLC0415

        missing = ensure_tesseract_languages(lang)
        if missing:
            raise RuntimeError(
                f"[TesseractOCR] Required language data files are not available and could not be "
                f"downloaded: {', '.join(missing)}. "
                "Install the corresponding tesseract-ocr language packages "
                "(e.g. apt-get install tesseract-ocr-deu) or ensure internet access so DocuElevate "
                "can download them automatically."
            )

        logger.info(f"[TesseractOCR] Processing {os.path.basename(file_path)} (lang={lang})")
        texts: List[str] = []
        photos = PhotoFallback()
        with closing(_iter_pdf_pages(convert_from_path, file_path, dpi=300)) as pages:
            for i, page_img in enumerate(pages):
                page_texts: List[str] = []
                for strip in _page_strips(page_img):
                    if strip is not page_img and archive is not None:
                        # The archive keeps positions per page, not per strip.
                        archive.close()
                    page_texts.append(self._read_image(pytesseract, strip, lang, archive, photos))
                page_text = "\n".join(page_texts)
                texts.append(page_text)
                logger.debug(f"[TesseractOCR] Page {i + 1}: {len(page_text)} chars")

        extracted_text = "\n".join(texts)
        logger.info(f"[TesseractOCR] Extracted {len(extracted_text)} chars total")

        return OCRResult(
            provider="tesseract",
            text=extracted_text,
            metadata={"photo_pages": photos.replaced},
        )

    @staticmethod
    def _read_image(
        pytesseract: Any, image: Any, lang: str, archive: Optional["ScanArchive"], photos: "PhotoFallback"
    ) -> str:
        """Return the text of one page, or of one strip of a very long page."""
        try:
            if archive is not None and archive.active:
                try:
                    from app.utils.processing_budget import remaining_time

                    # Ask the same Tesseract process for text and positions.
                    text, tsv = pytesseract.run_and_get_multiple_output(
                        image,
                        extensions=["txt", "tsv"],
                        lang=lang,
                        timeout=remaining_time(archive.deadline),
                    )
                except Exception:
                    archive.close()
                    text = pytesseract.image_to_string(image, lang=lang)
                else:
                    try:
                        archive.capture(image, text, tsv)
                    except Exception:
                        # The plain OCR result remains valid even when
                        # positions are missing or an image cannot be saved.
                        archive.close()
            else:
                text = pytesseract.image_to_string(image, lang=lang)
        except Exception as exc:
            if "Image too large" in str(exc):
                raise PageTooLargeError() from exc
            raise
        photo_text = photos.read_again(image, text)
        if photo_text is None:
            return text
        if archive is not None:
            # The archive holds positions from Tesseract, which misread this page.
            archive.close()
        return photo_text


class PhotoFallback:
    """Reads pages of one document again with the local photo engine where Tesseract failed.

    Active only with ``OCR_PHOTO_FALLBACK``. Tesseract drops whole paragraphs of
    a phone photo and still returns proper words for the rest, so the text alone
    does not show the loss. The page image does: a photo is lit unevenly.
    Scans are not read twice.
    """

    #: A long document in letters that neither engine knows must not block the worker.
    MAX_PAGES = 20
    #: Fewer characters than this on a page are worth a second look.
    SHORT_TEXT = 50
    #: The second text must be longer by this factor; otherwise Tesseract's text stays.
    MIN_GAIN = 1.1

    def __init__(self) -> None:
        """Start with no page read again."""
        self.enabled = getattr(settings, "ocr_photo_fallback", False) is True
        self.tried = 0
        self.replaced = 0

    def read_again(self, page: Any, text: str) -> Optional[str]:
        """Return a better text for ``page``, or ``None`` to keep ``text``."""
        if not self.enabled or self.tried >= self.MAX_PAGES:
            return None
        from app.utils import local_ocr
        from app.utils.text_quality import assess_text

        try:
            usable = assess_text(text).usable
            if usable and len(text.strip()) >= self.SHORT_TEXT and not local_ocr.light_is_uneven(page):
                return None
            self.tried += 1
            second = local_ocr.get_reader().read_page(page)
        except Exception as exc:
            # Without the models the document keeps the text it has; do not try again on every page.
            logger.warning("[PhotoFallback] Page keeps the text from Tesseract: %s", exc)
            self.enabled = False
            return None
        if not second.strip() or not assess_text(second).usable:
            return None
        gain = sum(map(str.isalnum, second)) / max(1, sum(map(str.isalnum, text)))
        if usable and gain < self.MIN_GAIN:
            return None
        self.replaced += 1
        return second


class RapidOCRProvider(OCRProvider):
    """OCR with the small PaddleOCR models, as the RapidOCR project runs them (local, no cloud).

    Reads phone photos that Tesseract cannot read. Needs ``onnxruntime``
    (``requirements-local-ai.txt``, included in the lite image). The models are
    pinned by checksum, see :mod:`app.utils.local_ocr`. Reads all languages with
    Latin letters, so there is no language setting.
    """

    name = "rapidocr"

    def process(self, file_path: str) -> OCRResult:
        """Read every page of the PDF."""
        from pdf2image import convert_from_path

        from app.utils.local_ocr import get_reader

        reader = get_reader()
        with closing(_iter_pdf_pages(convert_from_path, file_path, dpi=200)) as pages:
            texts = [reader.read_page(page) for page in pages]
        extracted_text = "\n".join(texts)
        logger.info("[RapidOCR] Extracted %d chars from %d page(s)", len(extracted_text), len(texts))
        return OCRResult(provider=self.name, text=extracted_text)


class EasyOCRProvider(OCRProvider):
    """OCR via EasyOCR (self-hosted, deep-learning based).

    Requires the ``easyocr`` package to be installed.

    Config knobs (from :class:`~app.config.Settings`):
    - ``easyocr_languages`` – comma-separated list of language codes
      (default: ``"en"``).
    - ``easyocr_gpu`` – whether to use GPU acceleration (default: ``False``).

    The optional *language* constructor argument accepts a Tesseract-style
    language string (e.g. ``"eng+deu"``) which is automatically translated to
    EasyOCR codes (e.g. ``["en", "de"]``), overriding the global
    ``easyocr_languages`` setting for this provider instance.
    """

    name = "easyocr"

    def __init__(self, language: Optional[str] = None) -> None:
        """Initialise the EasyOCR provider.

        Args:
            language: Optional Tesseract-style language code(s) (e.g. ``"eng+deu"``)
                or a comma-separated EasyOCR language list (e.g. ``"en,de"``).
                Pass ``None`` or ``"auto"`` to use the global ``easyocr_languages``
                setting.
        """
        self._language_override: Optional[str] = language if language and language != "auto" else None

    def process(self, file_path: str) -> OCRResult:
        try:
            import easyocr
            from pdf2image import convert_from_path
        except ImportError as exc:
            raise RuntimeError(
                "easyocr and pdf2image are required for the EasyOCR provider. "
                "Install them with: pip install easyocr pdf2image"
            ) from exc

        if self._language_override:
            # Convert Tesseract-style codes to EasyOCR codes
            langs = _tesseract_codes_to_easyocr(self._language_override)
        else:
            lang_str = getattr(settings, "easyocr_languages", None) or "en"
            langs = [lang.strip() for lang in lang_str.split(",") if lang.strip()]
        gpu = getattr(settings, "easyocr_gpu", False)

        logger.info(f"[EasyOCR] Processing {os.path.basename(file_path)} (langs={langs}, gpu={gpu})")
        # easyocr.Reader automatically downloads missing models on first use;
        # log a clear message so operators know a download may be in progress.
        logger.info(f"[EasyOCR] Initialising reader for langs={langs} (models will be downloaded if absent)")
        reader = easyocr.Reader(langs, gpu=gpu)
        texts: List[str] = []
        with closing(_iter_pdf_pages(convert_from_path, file_path, dpi=300)) as pages:
            for i, page_img in enumerate(pages):
                result = reader.readtext(page_img, detail=0, paragraph=True)
                page_text = "\n".join(result)
                texts.append(page_text)
                logger.debug(f"[EasyOCR] Page {i + 1}: {len(page_text)} chars")

        extracted_text = "\n".join(texts)
        logger.info(f"[EasyOCR] Extracted {len(extracted_text)} chars total")

        return OCRResult(
            provider="easyocr",
            text=extracted_text,
        )


class MistralOCRProvider(OCRProvider):
    """OCR via Mistral's dedicated OCR API (``/v1/ocr``).

    For **PDF** files the document is first uploaded to the Mistral Files API
    (``POST /v1/files``) to obtain a signed URL, then the OCR endpoint is
    called with ``document_url``.  For **image** files (JPEG, PNG, GIF, WEBP,
    BMP, TIFF) the file is base64-encoded and passed directly as
    ``image_url``.  Passing a PDF as a ``data:application/pdf`` data-URI to
    the image path is explicitly rejected by the API and will produce a 422
    error, so the two paths are kept strictly separate.

    Config knobs (from :class:`~app.config.Settings`):
    - ``mistral_api_key`` – Mistral API key.
    - ``mistral_ocr_model`` – model name (default: ``"mistral-ocr-latest"``).
    """

    name = "mistral"

    # MIME types that may be sent as base64 image_url payloads
    _IMAGE_MIME_TYPES: frozenset = frozenset(
        {
            "image/jpeg",
            "image/png",
            "image/gif",
            "image/webp",
            "image/bmp",
            "image/tiff",
        }
    )

    def process(self, file_path: str) -> OCRResult:
        from app.utils.ai_consent import ensure_ai_allowed

        ensure_ai_allowed("Cloud OCR")

        import base64
        import mimetypes

        try:
            import requests as req
        except ImportError as exc:
            raise RuntimeError("requests package is required for the Mistral OCR provider.") from exc

        api_key = self._setting("mistral_api_key")
        if not api_key:
            raise ValueError("MISTRAL_API_KEY must be set when using the Mistral OCR provider.")

        model = self._setting("mistral_ocr_model") or "mistral-ocr-latest"
        base_url = "https://api.mistral.ai/v1"
        auth_headers: Dict[str, str] = {"Authorization": f"Bearer {api_key}"}

        logger.info(f"[MistralOCR] Processing {os.path.basename(file_path)} with {model}")

        # Determine MIME type from extension, falling back to magic bytes.
        mime_type, _ = mimetypes.guess_type(file_path)
        if mime_type is None:
            with open(file_path, "rb") as fh:
                magic = fh.read(5)
            if magic.startswith(b"%PDF-"):
                mime_type = "application/pdf"
            else:
                raise ValueError(
                    f"[MistralOCR] Cannot determine file type for '{os.path.basename(file_path)}'. "
                    "Supported types: PDF, JPEG, PNG, GIF, WEBP, BMP, TIFF."
                )

        document: Dict[str, Any]
        if mime_type == "application/pdf":
            document = self._upload_pdf_and_get_document(file_path, base_url, auth_headers, req)
        elif mime_type in self._IMAGE_MIME_TYPES:
            with open(file_path, "rb") as fh:
                img_b64 = base64.b64encode(fh.read()).decode("utf-8")
            document = {
                "type": "image_url",
                "image_url": f"data:{mime_type};base64,{img_b64}",
            }
        else:
            raise ValueError(
                f"[MistralOCR] Unsupported file type '{mime_type}' for "
                f"'{os.path.basename(file_path)}'. "
                "Supported types: PDF, JPEG, PNG, GIF, WEBP, BMP, TIFF."
            )

        ocr_payload: Dict[str, Any] = {"model": model, "document": document}

        resp = req.post(
            f"{base_url}/ocr",
            headers={**auth_headers, "Content-Type": "application/json"},
            json=ocr_payload,
            timeout=300,
        )
        resp.raise_for_status()
        ocr_data = resp.json()

        pages = ocr_data.get("pages", [])
        extracted_text = "\n\n".join(page.get("markdown", "") for page in pages).strip()
        logger.info(f"[MistralOCR] Extracted {len(extracted_text)} chars from {len(pages)} page(s)")

        return OCRResult(provider="mistral", text=extracted_text)

    def _upload_pdf_and_get_document(
        self,
        file_path: str,
        base_url: str,
        auth_headers: Dict[str, str],
        req: Any,
    ) -> Dict[str, Any]:
        """Upload *file_path* to the Mistral Files API and return an OCR document dict.

        Args:
            file_path: Local path to the PDF file.
            base_url: Mistral API base URL.
            auth_headers: Dict containing the ``Authorization`` header.
            req: The ``requests`` module (injected to allow mocking in tests).

        Returns:
            A document dict suitable for the ``/v1/ocr`` payload, e.g.
            ``{"type": "document_url", "document_url": "https://..."}``.

        Raises:
            requests.HTTPError: If the Files API upload or URL retrieval fails.
        """
        logger.info(f"[MistralOCR] Uploading '{os.path.basename(file_path)}' to Mistral Files API")

        with open(file_path, "rb") as fh:
            upload_resp = req.post(
                f"{base_url}/files",
                headers=auth_headers,
                files={"file": (os.path.basename(file_path), fh, "application/pdf")},
                data={"purpose": "ocr"},
                timeout=300,
            )
        upload_resp.raise_for_status()
        file_id = upload_resp.json()["id"]

        logger.info(f"[MistralOCR] Uploaded file id={file_id}; fetching signed URL")

        url_resp = req.get(
            f"{base_url}/files/{file_id}/url",
            headers=auth_headers,
            params={"expiry": 24},
            timeout=30,
        )
        url_resp.raise_for_status()
        signed_url: str = url_resp.json()["url"]

        return {"type": "document_url", "document_url": signed_url}


class GoogleDocAIOCRProvider(OCRProvider):
    """OCR via Google Cloud Document AI.

    Config knobs (from :class:`~app.config.Settings`):
    - ``google_docai_credentials_json`` – Service account JSON (optional;
      falls back to ``google_drive_credentials_json`` or ADC).
    - ``google_docai_project_id`` – GCP project ID (required).
    - ``google_docai_processor_id`` – Document AI processor ID (required).
    - ``google_docai_location`` – processor location, e.g. ``"us"`` (default:
      ``"us"``).
    """

    name = "google_docai"

    def process(self, file_path: str) -> OCRResult:
        from app.utils.ai_consent import ensure_ai_allowed

        ensure_ai_allowed("Cloud OCR")

        try:
            from google.cloud import documentai
            from google.oauth2 import service_account
        except ImportError as exc:
            raise RuntimeError(
                "google-cloud-documentai is required for the Google Document AI OCR provider. "
                "Install it with: pip install google-cloud-documentai"
            ) from exc

        import json

        project_id = self._setting("google_docai_project_id")
        processor_id = self._setting("google_docai_processor_id")
        location = self._setting("google_docai_location") or "us"

        if not project_id or not processor_id:
            raise ValueError(
                "GOOGLE_DOCAI_PROJECT_ID and GOOGLE_DOCAI_PROCESSOR_ID must be set "
                "when using the Google Document AI OCR provider."
            )

        # Credentials: prefer dedicated docai key, then fall back to gdrive SA key
        creds_json = self._setting("google_docai_credentials_json") or (
            None if self._overrides is not None else getattr(settings, "google_drive_credentials_json", None)
        )

        creds = None
        if creds_json:
            try:
                creds_info = json.loads(creds_json)
                creds = service_account.Credentials.from_service_account_info(
                    creds_info,
                    scopes=["https://www.googleapis.com/auth/cloud-platform"],
                )
            except Exception as e:
                logger.warning(f"[GoogleDocAIOCR] Failed to parse credentials JSON: {e}; using ADC")

        client_options = {"api_endpoint": f"{location}-documentai.googleapis.com"}
        client = documentai.DocumentProcessorServiceClient(
            credentials=creds,
            client_options=client_options,
        )

        processor_name = client.processor_path(project_id, location, processor_id)

        with open(file_path, "rb") as f:
            raw_document = documentai.RawDocument(content=f.read(), mime_type="application/pdf")

        request = documentai.ProcessRequest(name=processor_name, raw_document=raw_document)
        result = client.process_document(request=request)
        document = result.document
        extracted_text = document.text or ""
        logger.info(f"[GoogleDocAIOCR] Extracted {len(extracted_text)} chars")

        return OCRResult(provider="google_docai", text=extracted_text)


class AWSTextractOCRProvider(OCRProvider):
    """OCR via AWS Textract.

    Reuses existing AWS credentials from settings (``aws_access_key_id``,
    ``aws_secret_access_key``, ``aws_region``).
    """

    name = "aws_textract"

    def process(self, file_path: str) -> OCRResult:
        from app.utils.ai_consent import ensure_ai_allowed

        ensure_ai_allowed("Cloud OCR")

        try:
            import boto3
        except ImportError as exc:
            raise RuntimeError("boto3 is required for the AWS Textract OCR provider.") from exc

        aws_access_key_id = self._setting("aws_access_key_id")
        aws_secret_access_key = self._setting("aws_secret_access_key")
        region = self._setting("aws_region") or "us-east-1"

        if not aws_access_key_id or not aws_secret_access_key:
            raise ValueError(
                "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY must be set when using the AWS Textract OCR provider."
            )

        logger.info(f"[AWSTextract] Processing {os.path.basename(file_path)} (region={region})")

        client = boto3.client(
            "textract",
            aws_access_key_id=aws_access_key_id,
            aws_secret_access_key=aws_secret_access_key,
            region_name=region,
        )

        with open(file_path, "rb") as f:
            document_bytes = f.read()

        response = client.detect_document_text(Document={"Bytes": document_bytes})

        lines: List[str] = []
        for block in response.get("Blocks", []):
            if block.get("BlockType") == "LINE":
                text = block.get("Text", "")
                if text:
                    lines.append(text)

        extracted_text = "\n".join(lines)
        logger.info(f"[AWSTextract] Extracted {len(extracted_text)} chars")

        return OCRResult(provider="aws_textract", text=extracted_text)


# ---------------------------------------------------------------------------
# Factory & multi-provider orchestration
# ---------------------------------------------------------------------------

_PROVIDER_MAP: Dict[str, type] = {
    "azure": AzureOCRProvider,
    "tesseract": TesseractOCRProvider,
    "easyocr": EasyOCRProvider,
    "rapidocr": RapidOCRProvider,
    "mistral": MistralOCRProvider,
    "google_docai": GoogleDocAIOCRProvider,
    "aws_textract": AWSTextractOCRProvider,
}

# Sorted list of known provider names (kept in sync with _PROVIDER_MAP)
KNOWN_OCR_PROVIDERS: List[str] = sorted(_PROVIDER_MAP.keys())

# Maximum characters per OCR result sent to the AI for merging.
# Keeping this bounded prevents excessively large prompts that would exhaust
# the model's context window or incur high token costs.
MAX_OCR_TEXT_FOR_AI_MERGE = 4000


def get_ocr_providers(language: Optional[str] = None) -> List[OCRProvider]:
    """Return a list of configured OCR provider instances.

    Reads ``settings.ocr_providers`` (comma-separated provider names) and
    returns one instantiated provider per entry.  Falls back to ``["tesseract"]``
    when the setting is absent.

    Args:
        language: Optional Tesseract-style language code(s) (e.g. ``"eng+deu"``)
            to override the global language settings for providers that support
            per-call language configuration (Tesseract and EasyOCR).  Pass
            ``None`` or ``"auto"`` to use the global settings.
    """
    raw = getattr(settings, "ocr_providers", None) or "tesseract"
    provider_names = [name.strip().lower() for name in raw.split(",") if name.strip()]

    from app.utils.ai_consent import CLOUD_OCR_PROVIDERS, ai_blocked, current_ai_owner

    if not ai_blocked():
        # The account brought its own cloud OCR credentials: use only that provider, with them.
        from app.utils.user_ai import user_ocr_config

        own = user_ocr_config(current_ai_owner())
        if own is not None:
            own_name, own_values = own
            own_provider = _PROVIDER_MAP[own_name]()
            own_provider._overrides = dict(own_values)
            logger.info("Using the account's own OCR credentials (%s)", own_name)
            return [own_provider]

    if ai_blocked():
        # The account has AI processing turned off: only local engines may see its pages.
        local_names = [name for name in provider_names if name not in CLOUD_OCR_PROVIDERS]
        if local_names != provider_names:
            logger.info("AI processing is off for this account; using local OCR only.")
        provider_names = local_names

    # Normalise "auto" to None so providers fall back to global settings
    effective_language = language if language and language != "auto" else None

    providers: List[OCRProvider] = []
    for name in provider_names:
        cls = _PROVIDER_MAP.get(name)
        if cls is None:
            logger.warning(f"Unknown OCR provider '{name}' in OCR_PROVIDERS – skipping.")
            continue
        # Pass language override to providers that support per-call language config
        if effective_language is not None and name in ("tesseract", "easyocr"):
            providers.append(cls(language=effective_language))
        else:
            providers.append(cls())
        logger.debug(f"Registered OCR provider: {name}")

    if not providers:
        logger.warning("No valid OCR providers configured, falling back to Tesseract.")
        providers.append(TesseractOCRProvider())

    return providers


def merge_ocr_results(results: List[OCRResult], filename: str) -> Tuple[str, Optional[str], Dict[int, float]]:
    """Select the best text from multiple OCR results.

    When only one result is available the text is returned as-is.  When
    multiple results exist the AI model is consulted to pick or merge the best
    version (controlled by ``settings.ocr_merge_strategy``).

    Args:
        results: Non-empty list of :class:`OCRResult` objects.
        filename: Document filename used for logging.

    Returns:
        A 3-tuple of ``(best_text, searchable_pdf_path, rotation_data)`` where
        *searchable_pdf_path* and *rotation_data* come from the first result
        that provides them.
    """
    if not results:
        return "", None, {}

    if len(results) == 1:
        r = results[0]
        return r.text, r.searchable_pdf_path, r.rotation_data

    strategy = getattr(settings, "ocr_merge_strategy", None) or "ai_merge"
    logger.info(f"Merging {len(results)} OCR results for {filename} (strategy={strategy})")

    # Best searchable PDF comes from the first provider that produced one
    searchable_pdf_path = next((r.searchable_pdf_path for r in results if r.searchable_pdf_path), None)
    # Best rotation data comes from the first provider that detected any
    rotation_data = next((r.rotation_data for r in results if r.rotation_data), {})

    from app.utils.ai_consent import ai_blocked

    if strategy == "ai_merge" and ai_blocked():
        strategy = "longest"

    if strategy == "primary":
        # Simply return the first result's text
        return results[0].text, searchable_pdf_path, rotation_data

    if strategy == "longest":
        best = max(results, key=lambda r: len(r.text))
        return best.text, searchable_pdf_path, rotation_data

    # Default: ai_merge – ask AI to pick/merge the best text
    try:
        from app.utils.ai_provider import get_ai_provider

        provider = get_ai_provider()
        model = settings.ai_model or settings.openai_model

        extracts_block = "\n\n".join(
            f"--- OCR Engine: {r.provider} ---\n{r.text[:MAX_OCR_TEXT_FOR_AI_MERGE]}" for r in results
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "You are an expert document editor. You will receive OCR extracts of the same document "
                    "produced by different OCR engines. Your task is to produce a single, clean, accurate "
                    "version of the text by cross-referencing all inputs. "
                    "Fix obvious OCR errors, preserve document structure, and return ONLY the final text."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Document: {filename}\n\n"
                    f"The following are OCR extracts from different engines:\n\n{extracts_block}\n\n"
                    "Please merge these into the most accurate version of the document text."
                ),
            },
        ]
        merged_text = provider.chat_completion(messages, model=model, temperature=0)
        logger.info(f"AI-merged OCR text: {len(merged_text)} chars for {filename}")
        return merged_text, searchable_pdf_path, rotation_data
    except Exception as exc:
        logger.error(f"AI merge failed for {filename}: {exc}; falling back to longest result")
        best = max(results, key=lambda r: len(r.text))
        return best.text, searchable_pdf_path, rotation_data
