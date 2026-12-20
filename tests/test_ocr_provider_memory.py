"""Regression tests for bounded PDF page rendering in local OCR providers."""

from unittest.mock import Mock, patch

import pytest


@pytest.mark.unit
def test_iter_pdf_pages_renders_and_closes_one_page_at_a_time():
    from app.utils.ocr_provider import _iter_pdf_pages

    pages = [Mock(name="page-1"), Mock(name="page-2")]
    calls = []

    def convert(_file_path, **kwargs):
        calls.append(kwargs)
        page_number = kwargs["first_page"]
        return [pages[page_number - 1]] if page_number <= len(pages) else []

    rendered = list(_iter_pdf_pages(convert, "/tmp/input.pdf", dpi=300))

    assert rendered == pages
    assert calls == [
        {"dpi": 300, "first_page": 1, "last_page": 1},
        {"dpi": 300, "first_page": 2, "last_page": 2},
        {"dpi": 300, "first_page": 3, "last_page": 3},
    ]
    for page in pages:
        page.close.assert_called_once_with()


@pytest.mark.unit
def test_iter_pdf_pages_closes_page_when_ocr_raises():
    from app.utils.ocr_provider import _iter_pdf_pages

    page = Mock(name="page")

    def convert(_file_path, **kwargs):
        return [page] if kwargs["first_page"] == 1 else []

    pages = _iter_pdf_pages(convert, "/tmp/input.pdf", dpi=300)
    next(pages)
    try:
        with pytest.raises(RuntimeError, match="OCR failed"):
            raise RuntimeError("OCR failed")
    finally:
        pages.close()

    page.close.assert_called_once_with()


@pytest.mark.unit
def test_tesseract_process_closes_page_when_ocr_raises(tmp_path):
    from app.utils.ocr_provider import TesseractOCRProvider

    pdf = tmp_path / "input.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    page = Mock(name="page")
    mock_pytesseract = Mock()
    mock_pytesseract.image_to_string.side_effect = RuntimeError("OCR failed")
    mock_pytesseract.pytesseract = Mock()
    mock_pdf2image = Mock()
    mock_pdf2image.convert_from_path.side_effect = [[page], []]

    with (
        patch.dict("sys.modules", {"pytesseract": mock_pytesseract, "pdf2image": mock_pdf2image}),
        patch("app.utils.ocr_provider.settings") as settings,
        patch("app.utils.ocr_language_manager.ensure_tesseract_languages", return_value=[]),
    ):
        settings.tesseract_cmd = None
        settings.tesseract_language = "eng"
        with pytest.raises(RuntimeError, match="OCR failed"):
            TesseractOCRProvider().process(str(pdf))

    page.close.assert_called_once_with()


@pytest.mark.unit
def test_iter_pdf_pages_closes_previous_page_when_render_fails():
    from app.utils.ocr_provider import _iter_pdf_pages

    page = Mock(name="page")

    def convert(_file_path, **kwargs):
        if kwargs["first_page"] == 1:
            return [page]
        raise RuntimeError("pdfinfo/render failed")

    with pytest.raises(RuntimeError, match="pdfinfo/render failed"):
        list(_iter_pdf_pages(convert, "/tmp/input.pdf", dpi=300))

    page.close.assert_called_once_with()


def _blank_pdf(path, width_pt: float, height_pt: float) -> str:
    """Write a one-page blank PDF with the given page size in points."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=width_pt, height=height_pt)
    with open(path, "wb") as handle:
        writer.write(handle)
    return str(path)


@pytest.mark.unit
def test_render_dpi_keeps_dpi_for_a4(tmp_path):
    pytest.importorskip("pdf2image")
    if not __import__("shutil").which("pdfinfo"):
        pytest.skip("pdfinfo not installed")
    from app.utils.ocr_provider import _render_dpi

    assert _render_dpi(_blank_pdf(tmp_path / "a4.pdf", 595, 842), 1, 300) == 300


@pytest.mark.unit
def test_render_dpi_lowers_dpi_for_poster_pages(tmp_path):
    """A page that would exceed Pillow's pixel limit at 300 DPI is rendered smaller."""
    pytest.importorskip("pdf2image")
    if not __import__("shutil").which("pdfinfo"):
        pytest.skip("pdfinfo not installed")
    from app.utils.ocr_provider import MAX_RENDER_PIXELS, _render_dpi

    # 2 x 1.2 m: about 335 million pixels at 300 DPI.
    width_pt, height_pt = 2000 / 25.4 * 72, 1200 / 25.4 * 72
    dpi = _render_dpi(_blank_pdf(tmp_path / "poster.pdf", width_pt, height_pt), 1, 300)

    assert 36 <= dpi < 300
    assert (width_pt / 72 * dpi) * (height_pt / 72 * dpi) <= MAX_RENDER_PIXELS


@pytest.mark.unit
def test_render_dpi_keeps_dpi_when_size_is_unknown():
    from app.utils.ocr_provider import _render_dpi

    assert _render_dpi("/nonexistent/input.pdf", 1, 300) == 300


@pytest.mark.unit
def test_iter_pdf_pages_renders_poster_within_pixel_limit(tmp_path):
    """Regression: a poster-sized page failed OCR with Pillow's decompression-bomb error."""
    pdf2image = pytest.importorskip("pdf2image")
    if not __import__("shutil").which("pdftoppm"):
        pytest.skip("poppler not installed")
    from app.utils.ocr_provider import MAX_RENDER_PIXELS, _iter_pdf_pages

    path = _blank_pdf(tmp_path / "poster.pdf", 2000 / 25.4 * 72, 1200 / 25.4 * 72)
    pages = _iter_pdf_pages(pdf2image.convert_from_path, path, dpi=300)
    try:
        page = next(pages)
        assert page.size[0] * page.size[1] <= MAX_RENDER_PIXELS
    finally:
        pages.close()


@pytest.mark.unit
def test_iter_pdf_pages_reports_pdf_without_pages(tmp_path):
    """Regression: a truncated PDF failed with Poppler's 'Unable to get page count'."""
    pdf2image = pytest.importorskip("pdf2image")
    if not __import__("shutil").which("pdfinfo"):
        pytest.skip("poppler not installed")
    from app.utils.ocr_provider import UnreadablePdfError, _iter_pdf_pages

    broken = tmp_path / "broken.pdf"
    broken.write_bytes(
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"
    )

    with pytest.raises(UnreadablePdfError, match="no readable page"):
        next(_iter_pdf_pages(pdf2image.convert_from_path, str(broken), dpi=300))
