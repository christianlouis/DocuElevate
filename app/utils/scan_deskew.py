"""Straighten scanned pages without decoding or re-encoding their images."""

import logging
import math
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import pikepdf
from pdf2image import convert_from_path

from app.utils.ocr_provider import _render_dpi
from app.utils.processing_budget import remaining_time

logger = logging.getLogger(__name__)

# Enough to measure the lines of text; the rendered page is thrown away afterwards.
MEASURE_DPI = 150
# Smaller tilts are not visible and lie within the measuring error.
MIN_ANGLE = 0.1

_ANGLE_RE = re.compile(r"^Deskew angle:\s*(-?\d+(?:\.\d+)?)", re.MULTILINE)


def _skew_angle(input_pdf_path: str, page_number: int, *, language: str, work: str, deadline: float) -> float:
    """Return how far a page has to be turned counter-clockwise, in degrees.

    Tesseract measures the lines of text, whichever side of the page is up. A
    page it cannot read (blank, a photo) has no angle and stays as it is.
    """
    dpi = _render_dpi(input_pdf_path, page_number, MEASURE_DPI)
    image_path = os.path.join(work, "page.png")
    with convert_from_path(
        input_pdf_path,
        dpi=dpi,
        grayscale=True,
        first_page=page_number,
        last_page=page_number,
        timeout=math.ceil(remaining_time(deadline)),
    )[0] as image:
        image.save(image_path, compress_level=1)
    proc = subprocess.run(  # noqa: S603
        ["tesseract", image_path, "stdout", "--psm", "2", "--dpi", str(dpi), "-l", language],  # noqa: S607
        capture_output=True,
        text=True,
        errors="replace",
        timeout=remaining_time(deadline),
        check=False,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    match = _ANGLE_RE.search(f"{proc.stdout}\n{proc.stderr}")
    return math.degrees(float(match.group(1))) if match else 0.0


def straighten_pages(
    input_pdf_path: str, output_pdf_path: str, *, language: str, scan_pages: list[int], timeout: float
) -> list[int]:
    """Straighten the given zero-based pages and return those that were tilted.

    OCRmyPDF's own ``--deskew`` replaces a page by one full-size picture. That
    made scans up to 15 times larger, above all the layered PDFs of office
    scanners and black-and-white pages. Here the page only gets a turned
    coordinate system, so its images keep their compression and every pixel.

    Nothing is written when no page is tilted.
    """
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(dir=Path(output_pdf_path).parent) as work:
        angles = {
            index: _skew_angle(input_pdf_path, index + 1, language=language, work=work, deadline=deadline)
            for index in scan_pages
        }
    tilted = {index: angle for index, angle in angles.items() if abs(angle) >= MIN_ANGLE}
    if not tilted:
        return []
    with pikepdf.open(input_pdf_path) as pdf:
        for index, angle in tilted.items():
            page = pdf.pages[index]
            left, bottom, right, top = (float(value) for value in page.mediabox)
            x, y = (left + right) / 2, (bottom + top) / 2
            turn = pikepdf.Matrix().translated(x, y).rotated(angle).translated(-x, -y)
            page.contents_add(b"q %s cm\n" % turn.encode(), prepend=True)
            page.contents_add(b"\nQ")
        pdf.save(output_pdf_path)
    logger.info("Straightened %s of %s scanned pages", len(tilted), len(scan_pages))
    return sorted(tilted)
