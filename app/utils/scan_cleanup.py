"""Bounded scan orientation, deskew and border removal on disposable working copies."""

import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pdf2image import convert_from_path
from pdf2image.exceptions import PDFPopplerTimeoutError, PopplerNotInstalledError
from PIL import Image
from pypdf import PageObject, PdfWriter
from pypdf.generic import RectangleObject

from app.config import settings
from app.utils.ocr_provider import embed_text_layer, run_scan_ocrmypdf
from app.utils.pdf_security import open_pdf_reader
from app.utils.processing_budget import ProcessingBudget


class ScanCleanupSkipped(Exception):
    """Provide a safe reason code and page count without exposing document data."""

    def __init__(self, reason: str, pages: int = 0) -> None:
        super().__init__(reason)
        self.reason = reason
        self.pages = pages


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


@contextmanager
def _time_limit(deadline: float) -> Iterator[None]:
    """Interrupt even a long Pillow or PDF operation in a prefork worker."""

    def expired(*_: Any) -> None:
        raise TimeoutError

    # Keep the cooperative deadline checks for threads and non-POSIX platforms.
    if (
        threading.current_thread() is not threading.main_thread()
        or not hasattr(signal, "setitimer")
        or signal.getitimer(signal.ITIMER_REAL)[0]
    ):
        yield
        return
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, _remaining(deadline))
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _crop_page(page: PageObject, image: Image.Image) -> bool:
    """Set PDF page boundaries from the bright paper area, retaining the original image."""
    paper = image.point(lambda value: 255 if value > 128 else 0)
    width, height = image.size
    # Deskew can fill the corner triangles white. Project the mask onto each
    # axis so a few bright edge pixels cannot expand the box to the full page.
    columns = paper.resize((width, 1), Image.Resampling.BOX).point(lambda value: 255 if value > 128 else 0).getbbox()
    rows = paper.resize((1, height), Image.Resampling.BOX).point(lambda value: 255 if value > 128 else 0).getbbox()
    if not columns or not rows:
        return False
    left, top, right, bottom = columns[0], rows[1], columns[2], rows[3]
    area = (right - left) * (bottom - top) / (width * height)
    if not 0.60 <= area <= 0.98:
        return False
    # Poppler rendered the displayed page. Match its orientation and invert
    # the top-left image origin to the bottom-left PDF coordinate system.
    if page.rotation:
        page.transfer_rotation_to_content()
    box = page.mediabox
    x, y = float(box.left), float(box.bottom)
    w, h = float(box.width), float(box.height)
    crop = RectangleObject(
        (
            x + w * max(0, left / width - 0.02),
            y + h * max(0, 1 - bottom / height - 0.02),
            x + w * min(1, right / width + 0.02),
            y + h * min(1, 1 - top / height + 0.02),
        )
    )
    page.cropbox = crop
    page.mediabox = crop
    return True


def _crop_scans(path: Path, scans: list[int], pages: int, deadline: float) -> list[int]:
    """Render one grayscale page at a time and write only when a crop is needed."""
    cropped = []
    writer = PdfWriter(clone_from=str(path))
    if len(writer.pages) != pages:
        raise ScanCleanupSkipped("invalid_output", pages)
    for index in scans:
        page = writer.pages[index]
        # Refuse pathological dimensions before allocating the 100 dpi raster.
        if float(page.mediabox.width * page.mediabox.height) * (100 / 72) ** 2 > 32_000_000:
            raise ScanCleanupSkipped("size_limit", pages)
        with convert_from_path(
            str(path),
            dpi=100,
            grayscale=True,
            first_page=index + 1,
            last_page=index + 1,
            timeout=_remaining(deadline),
        )[0] as image:
            if _crop_page(page, image):
                cropped.append(index)
    if cropped:
        writer.write(path)
    return cropped


def clean_scan(
    input_pdf: str, output_pdf: str, *, language: str, embedded_pages: list[str] | None = None
) -> dict[str, Any]:
    """Clean image-only pages atomically. Page indices are zero-based, like Azure's.

    Pass an empty embedded_pages list for Tesseract with searchable output.
    It receives the recognized text separately from the safe log fields.
    Otherwise recognition remains disabled.
    Failures raise ScanCleanupSkipped and leave both paths untouched.
    """
    started = time.monotonic()
    source, target = Path(input_pdf), Path(output_pdf)
    pages = 0
    try:
        if source.stat().st_size > 100 * 1024 * 1024:
            raise ScanCleanupSkipped("size_limit")
        with _time_limit(started + 60), source.open("rb") as stream:
            reader = open_pdf_reader(stream)
            pages = len(reader.pages)
            if pages > settings.scan_cleanup_max_pages:
                raise ScanCleanupSkipped("page_limit", pages)
            deadline = started + ProcessingBudget(pages).remaining()
            scans = [index for index, page in enumerate(reader.pages) if not (page.extract_text() or "").strip()]

        with _time_limit(deadline), tempfile.TemporaryDirectory(dir=target.parent) as work:
            candidate = Path(work) / "cleaned.pdf"
            rotated: list[int] = []
            cropped: list[int] = []
            if scans:
                timeout = math.ceil(_remaining(deadline))
                if embedded_pages is not None:
                    embedded = embed_text_layer(
                        str(source),
                        str(candidate),
                        language=language,
                        scan_pages=scans,
                        timeout=timeout,
                        rotated_pages=rotated,
                    )
                    if not embedded:
                        raise ScanCleanupSkipped("unavailable", pages)
                    # Preserve a completed recognition even if border rendering
                    # later fails. Never expose the text in the processing log.
                    with candidate.open("rb") as stream:
                        recognized = open_pdf_reader(stream)
                        if len(recognized.pages) != pages:
                            raise ScanCleanupSkipped("invalid_output", pages)
                        embedded_pages.extend([page.extract_text() or "" for page in recognized.pages])
                else:
                    rotated = run_scan_ocrmypdf(
                        str(source), str(candidate), language=language, scan_pages=scans, timeout=timeout
                    )
                cropped = _crop_scans(candidate, scans, pages, deadline)
            elif source != target:
                shutil.copyfile(source, candidate)
            _remaining(deadline)
            if scans or source != target:
                os.replace(candidate, target)
        return {"pages": pages, "rotated": rotated, "deskewed": bool(scans), "cropped": cropped}
    except ScanCleanupSkipped:
        raise
    except (TimeoutError, subprocess.TimeoutExpired, PDFPopplerTimeoutError) as exc:
        raise ScanCleanupSkipped("budget_exhausted", pages) from exc
    except (FileNotFoundError, PopplerNotInstalledError) as exc:
        raise ScanCleanupSkipped("unavailable", pages) from exc
    except subprocess.CalledProcessError as exc:
        # OCRmyPDF's missing_dependency exit code includes Tesseract and its language data.
        reason = "unavailable" if exc.returncode == 3 else "failed"
        raise ScanCleanupSkipped(reason, pages) from exc
    except Exception as exc:
        raise ScanCleanupSkipped("failed", pages) from exc
