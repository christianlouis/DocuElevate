"""Pages that are longer than Tesseract accepts are read in strips (#1897)."""

import shutil
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fpdf import FPDF
from PIL import Image, ImageChops, ImageDraw

from app.tasks.process_with_ocr import process_with_ocr
from app.utils.ocr_provider import (
    STRIP_LENGTH,
    TESSERACT_MAX_SIDE,
    PageTooLargeError,
    TesseractOCRProvider,
    _page_strips,
)
from app.utils.pdf_security import PAGE_TOO_LARGE_MESSAGE

pytestmark = pytest.mark.unit

LINE_STEP, LINE_HEIGHT = 50, 30


def _page_of_lines(length: int) -> Image.Image:
    """Return a tall page with a solid bar for every line of text."""
    page = Image.new("RGB", (200, length), "white")
    draw = ImageDraw.Draw(page)
    for top in range(0, length - LINE_HEIGHT, LINE_STEP):
        for left in range(10, 190, 20):
            draw.rectangle((left, top, left + 9, top + LINE_HEIGHT - 1), fill="black")
    return page


@pytest.mark.parametrize("size", [(2480, 3508), (3508, 2480), (100, TESSERACT_MAX_SIDE)])
def test_normal_page_is_not_touched(size):
    page = Image.new("L", size)
    assert [strip is page for strip in _page_strips(page)] == [True]


@pytest.mark.parametrize("wide", [False, True])
def test_strips_cover_the_page_once_and_cut_between_lines(wide):
    page = _page_of_lines(40_000)
    if wide:
        page = page.transpose(Image.Transpose.TRANSPOSE)
    rebuilt = Image.new("RGB", page.size)
    position = 0
    for strip in _page_strips(page):
        rebuilt.paste(strip, (position, 0) if wide else (0, position))
        assert max(strip.size) <= STRIP_LENGTH
        assert position % LINE_STEP == 0 or position % LINE_STEP >= LINE_HEIGHT  # not inside a line
        position += strip.width if wide else strip.height
    assert position == 40_000
    assert ImageChops.difference(page, rebuilt).getbbox() is None


def test_page_without_a_gap_is_still_read_completely():
    page = Image.effect_noise((60, 33_000), 80)
    assert sum(strip.height for strip in _page_strips(page)) == 33_000


def _long_pdf(path: Path) -> str:
    pdf = FPDF(unit="pt", format=(650, 20_000))
    pdf.set_auto_page_break(False)
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    for number, top in enumerate((60, 5_000, 10_000, 15_000, 19_950)):
        pdf.text(40, top, f"Invoice number {1000 + number} was paid")
    pdf.output(str(path))
    return str(path)


@pytest.mark.skipif(not (shutil.which("tesseract") and shutil.which("pdftoppm")), reason="needs Tesseract and Poppler")
def test_text_from_top_and_bottom_of_a_long_page(tmp_path):
    archive = Mock(active=True, deadline=None)
    archive.close.side_effect = lambda: setattr(archive, "active", False)
    with patch("app.utils.ocr_language_manager.ensure_tesseract_languages", return_value=[]):
        text = TesseractOCRProvider("eng").process(_long_pdf(tmp_path / "long.pdf"), archive=archive).text
    found = [word for word in text.split() if word.isdigit()]
    assert found == ["1000", "1001", "1002", "1003", "1004"]  # in order, each once
    archive.capture.assert_not_called()  # positions per strip would be wrong on the page


@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="needs Poppler")
def test_every_strip_reaches_tesseract(tmp_path):
    """The same without Tesseract, which the test machine may lack."""
    seen: list[tuple[int, int]] = []

    def read(image, lang):
        seen.append(image.size)
        return f"part {len(seen)}"

    with (
        patch("app.utils.ocr_language_manager.ensure_tesseract_languages", return_value=[]),
        patch("pytesseract.image_to_string", side_effect=read),
    ):
        text = TesseractOCRProvider("eng").process(_long_pdf(tmp_path / "long.pdf")).text
    assert len(seen) > 1 and sum(height for _, height in seen) > TESSERACT_MAX_SIDE
    assert text == "\n".join(f"part {n + 1}" for n in range(len(seen)))


@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="needs Poppler")
@pytest.mark.parametrize("where", ["render", "read"])
def test_page_that_is_too_large_anyway(tmp_path, where):
    failure = (
        patch("pdf2image.convert_from_path", side_effect=Image.DecompressionBombError("too many pixels"))
        if where == "render"
        else patch("pytesseract.image_to_string", side_effect=RuntimeError("(1, 'Image too large: (9, 40000)')"))
    )
    with failure, patch("app.utils.ocr_language_manager.ensure_tesseract_languages", return_value=[]):
        with pytest.raises(PageTooLargeError, match="too large for text recognition"):
            TesseractOCRProvider("eng").process(_long_pdf(tmp_path / "long.pdf"))


@pytest.mark.parametrize(
    ("errors", "permanent"),
    [([PageTooLargeError()], True), ([PageTooLargeError(), ConnectionError("cloud is away")], False)],
)
def test_task_fails_once_with_a_clear_message(tmp_path, errors, permanent):
    """A second engine that failed for another reason may still succeed later, so that is tried again."""
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / "long.pdf").write_bytes(b"%PDF")
    providers = [Mock(process=Mock(side_effect=error)) for error in errors]
    for provider in providers:
        provider.name = "azure"
    with (
        patch("app.tasks.process_with_ocr.settings", Mock(workdir=str(tmp_path))),
        patch("app.tasks.process_with_ocr.get_ocr_providers", return_value=providers),
        patch("app.tasks.process_with_ocr.log_task_progress") as log,
        patch.object(process_with_ocr, "retry", side_effect=RuntimeError("tried again")) as retry,
    ):
        with pytest.raises(PageTooLargeError if permanent else RuntimeError):
            process_with_ocr.run("long.pdf")
    assert retry.called is not permanent
    step, status, message = log.call_args.args[1:4]
    assert (step, status) == ("process_with_ocr", "failure")
    assert (message == PAGE_TOO_LARGE_MESSAGE) is permanent
