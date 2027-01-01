"""Tests for app/tasks/convert_to_pdf.py module."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from PIL import Image
from pypdf import PdfReader

from app.config import settings
from app.tasks.convert_to_pdf import PermanentConversionError, TransientConversionError, convert_to_pdf
from app.utils import hash_file


@pytest.mark.unit
@pytest.mark.parametrize("configured", [False, True])
def test_image_conversion_preserves_document_context(tmp_path: Path, configured: bool) -> None:
    """Keep the original scan, every TIFF page and the existing processing context."""
    source = tmp_path / "stored.tiff"
    first = Image.new("1", (48, 32), 1)
    first.save(source, save_all=True, append_images=[Image.new("I;16", (32, 48), 32768)])
    original = source.read_bytes()
    pdf = source.with_suffix(".pdf")
    response = Mock(status_code=200, content=b"%PDF-1.4 from Gotenberg")
    with (
        patch.object(settings, "gotenberg_url", "http://gotenberg:3000" if configured else "  "),
        patch("app.tasks.convert_to_pdf.requests.post", return_value=response) as post,
        patch("app.tasks.convert_to_pdf.mark_bulk_processing"),
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.process_document.delay") as process,
    ):
        result = convert_to_pdf.__wrapped__(
            str(source),
            original_filename="Invoice.TIFF",
            owner_id="owner",
            file_id=42,
            source_integration_id=7,
            quality_level="standard",
        )

    assert result == str(pdf)
    assert source.read_bytes() == original
    process.assert_called_once_with(
        str(pdf),
        original_filename="Invoice.pdf",
        owner_id="owner",
        file_id=42,
        source_integration_id=7,
        quality_level="standard",
    )
    if configured:
        post.assert_called_once()
        assert post.call_args.args[0] == "http://gotenberg:3000/forms/libreoffice/convert"
        assert pdf.read_bytes() == response.content
    else:
        post.assert_not_called()
        pages = [page.images[0].image for page in PdfReader(pdf).pages]
        assert [page.size for page in pages] == [(48, 32), (32, 48)]
        assert 125 <= pages[1].getpixel((0, 0))[0] <= 130


@pytest.mark.unit
def test_transparent_png_is_flattened_on_white(tmp_path: Path) -> None:
    """Transparent black pixels must not turn a scan into a black page."""
    source = tmp_path / "scan.png"
    Image.new("RGBA", (32, 32), (0, 0, 0, 0)).save(source)
    with (
        patch.object(settings, "gotenberg_url", ""),
        patch("app.tasks.convert_to_pdf.requests.post") as post,
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.process_document.delay") as process,
    ):
        result = convert_to_pdf.__wrapped__(str(source))

    post.assert_not_called()
    assert result and PdfReader(result).pages[0].images[0].image.getpixel((0, 0)) == (255, 255, 255)
    process.assert_called_once_with(
        result, file_id=None, owner_id=None, source_filehash=hash_file(str(source)), sent_file=str(source)
    )


@pytest.mark.unit
def test_invalid_image_is_permanent_without_gotenberg(tmp_path: Path) -> None:
    """A bad image never reaches OCR or replaces the output of a previous attempt."""
    source = tmp_path / "bad.jpg"
    source.write_bytes(b"invalid image")
    pdf = source.with_suffix(".pdf")
    pdf.write_bytes(b"previous output")
    with (
        patch.object(settings, "gotenberg_url", ""),
        patch("app.tasks.convert_to_pdf.requests.post") as post,
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.mark_bulk_terminal_failure") as failure,
        patch("app.tasks.convert_to_pdf.process_document.delay") as process,
    ):
        assert convert_to_pdf.__wrapped__(str(source)) is None
        with pytest.raises(PermanentConversionError):
            convert_to_pdf.__wrapped__(str(source), raise_on_error=True)

    failure.assert_called_once()
    post.assert_not_called()
    process.assert_not_called()
    assert pdf.read_bytes() == b"previous output"


@pytest.mark.unit
def test_image_conversion_keeps_existing_pdf(tmp_path: Path) -> None:
    """Files with the same stem can be staged together by a watch folder."""
    source = tmp_path / "scan.jpg"
    Image.new("RGB", (32, 24)).save(source)
    existing = source.with_suffix(".pdf")
    existing.write_bytes(b"separate document")
    with (
        patch.object(settings, "gotenberg_url", ""),
        patch("app.tasks.convert_to_pdf.requests.post") as post,
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.process_document.delay") as process,
    ):
        result = convert_to_pdf.__wrapped__(str(source))

    post.assert_not_called()
    assert existing.read_bytes() == b"separate document"
    assert result and len(PdfReader(result).pages) == 1
    process.assert_called_once_with(
        result,
        original_filename="scan.pdf",
        file_id=None,
        owner_id=None,
        source_filehash=hash_file(str(source)),
        sent_file=str(source),
    )


@pytest.mark.unit
def test_local_image_dispatch_failure_is_retryable(tmp_path: Path) -> None:
    """Intake may retry if the PDF was converted but the broker was unavailable."""
    source = tmp_path / "scan.jpeg"
    Image.new("RGB", (32, 32)).save(source)
    with (
        patch.object(settings, "gotenberg_url", ""),
        patch("app.tasks.convert_to_pdf.requests.post") as post,
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.process_document.delay", side_effect=ConnectionError),
        pytest.raises(TransientConversionError),
    ):
        convert_to_pdf.__wrapped__(str(source), raise_on_error=True)
    post.assert_not_called()


@pytest.mark.unit
class TestConvertToPdfMimeTypes:
    """Tests for file type detection in convert_to_pdf."""

    def test_office_extensions_set(self):
        """Test that the task module is importable."""
        assert callable(convert_to_pdf)

    @patch("app.tasks.convert_to_pdf.requests")
    @patch("app.tasks.convert_to_pdf.process_document")
    @patch("app.tasks.convert_to_pdf.log_task_progress")
    def test_convert_with_no_gotenberg_url(self, mock_log, mock_process, mock_requests):
        """Test convert_to_pdf when gotenberg_url is not configured."""
        with patch("app.tasks.convert_to_pdf.settings") as mock_settings:
            mock_settings.gotenberg_url = None

            convert_to_pdf.request.id = "test-task-id"
            result = convert_to_pdf.__wrapped__("/tmp/test.docx")
            assert result is None

    @patch("app.tasks.convert_to_pdf.requests")
    @patch("app.tasks.convert_to_pdf.process_document")
    @patch("app.tasks.convert_to_pdf.log_task_progress")
    def test_convert_exception_handling(self, mock_log, mock_process, mock_requests, tmp_path):
        """Test convert_to_pdf exception handling."""
        test_file = tmp_path / "test.docx"
        test_file.write_bytes(b"test content")

        mock_requests.post.side_effect = Exception("Connection error")

        with patch("app.tasks.convert_to_pdf.settings") as mock_settings:
            mock_settings.gotenberg_url = "http://localhost:3000"
            mock_settings.http_request_timeout = 30

            convert_to_pdf.request.id = "test-task-id"
            result = convert_to_pdf.__wrapped__(str(test_file))
            assert result is None
