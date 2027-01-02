"""Upload service switches on lite and fully configured instances."""

import hashlib
import json
import re
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from app.config import settings
from app.tasks.convert_to_pdf import convert_to_pdf
from app.utils.allowed_types import (
    ALLOWED_EXTENSIONS,
    ALLOWED_MIME_TYPES,
    EINVOICE_EXTENSIONS,
    EINVOICE_MIME_TYPES,
    get_allowed_types_for_categories,
)

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
CONVERSION_REQUIRED = "This format needs the conversion service. Upload a PDF or a supported image."


@pytest.mark.integration
@pytest.mark.parametrize("configured", [False, True])
def test_picker_and_queue_agree_on_upload_formats(client: TestClient, configured: bool) -> None:
    """The upload page and the global queue only advertise available formats."""
    with patch.object(settings, "gotenberg_url", "http://gotenberg:3000" if configured else ""):
        response = client.get("/upload")
    assert response.status_code == 200
    html = response.text
    picker = html.split('id="fileInput"', 1)[1].split(">", 1)[0]
    assert "application/pdf" in picker
    assert ("image/*" in picker) is configured
    assert (DOCX in picker) is configured
    queue = html.split('id="globalUploadQueueFileInput"', 1)[1].split(">", 1)[0]
    assert (".docx" in queue) is configured
    assert ".pdf" in queue and ".jpg" in queue

    mimes, extensions = get_allowed_types_for_categories(["pdf", "images"])
    mimes -= {"image/svg+xml", "image/heic", "image/heif"}
    extensions -= {".svg", ".heic", ".heif"}
    # E-invoice XML is rendered locally (#1559), so lite instances accept it too.
    mimes |= EINVOICE_MIME_TYPES
    extensions |= EINVOICE_EXTENSIONS
    if not configured:
        assert set(picker.split('accept="', 1)[1].split('"', 1)[0].split(",")) == mimes
    for key, expected in (
        ("allowedExtensions", ALLOWED_EXTENSIONS if configured else extensions),
        ("allowedMimeTypes", ALLOWED_MIME_TYPES if configured else mimes),
    ):
        match = re.search(rf"{key}:\s*(\[[^\]]*\])", html)
        assert match and set(json.loads(match.group(1))) == expected
    assert (CONVERSION_REQUIRED in html) is not configured


@pytest.mark.integration
@pytest.mark.parametrize(
    ("filename", "mime"),
    [
        ("photo.JPG", "image/jpeg"),
        ("scan.png", "image/png"),
        ("fax.tif", "image/tiff"),
        ("logo.gif", "image/gif"),
        ("paper.webp", "image/webp"),
        ("scan.bmp", "image/bmp"),
    ],
)
def test_image_upload_without_gotenberg(client: TestClient, tmp_path: Path, filename: str, mime: str) -> None:
    """Run the worker with the actual arguments queued by the Lite uploader."""
    data = BytesIO()
    Image.new("RGB", (32, 24), "white").save(data, format=mime.split("/")[1].upper())
    with (
        patch.object(settings, "gotenberg_url", ""),
        patch.object(settings, "workdir", str(tmp_path)),
        # Patch the module attribute: setting .delay on the Celery task proxy does not stick on every platform.
        patch("app.api.files.convert_to_pdf") as queued_task,
        patch("app.tasks.convert_to_pdf.requests.post") as post,
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.process_document.delay") as process,
    ):
        queued = queued_task.delay
        queued.return_value = Mock(id="image-upload")
        response = client.post("/api/ui-upload", files={"file": (filename, data.getvalue(), mime)})
        assert response.status_code == 200
        queued.assert_called_once()
        result = convert_to_pdf.__wrapped__(*queued.call_args.args, **queued.call_args.kwargs)

    post.assert_not_called()
    assert result and len(PdfReader(result).pages) == 1
    assert Path(queued.call_args.args[0]).read_bytes() == data.getvalue()
    process.assert_called_once_with(
        result,
        original_filename=Path(filename).stem + ".pdf",
        file_id=None,
        owner_id=queued.call_args.kwargs["owner_id"],
        # The uploaded image, not the generated PDF, identifies the document for the duplicate check.
        source_filehash=hashlib.sha256(data.getvalue()).hexdigest(),
        sent_file=queued.call_args.args[0],
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "filename", "mime"),
    [
        ("/api/ui-upload", "contract.docx", DOCX),
        ("/api/ui-upload", "contract.DOCX", "application/pdf"),
        ("/api/ui-upload", "renamed.pdf", "application/MSWORD; charset=utf-8"),
        ("/api/ui-upload", "vector.SVG", "application/octet-stream"),
        ("/api/ui-upload", "photo.jpg", "image/heic"),
        ("/api/ui-upload", "photo.heif", "image/jpeg"),
        ("/api/intake/documents", "table.ods", "application/octet-stream"),
        ("/api/automation/actions/upload", "chart.pptx", "application/octet-stream"),
    ],
)
def test_upload_requires_converter_before_storage(
    client: TestClient, tmp_path: Path, path: str, filename: str, mime: str
) -> None:
    """Neither an alternate upload endpoint nor a misleading MIME bypasses the refusal."""
    with (
        patch.object(settings, "gotenberg_url", ""),
        patch.object(settings, "workdir", str(tmp_path)),
        patch("app.api.automation.get_current_user", return_value={"sub": "uploader"}),
        patch("app.tasks.convert_to_pdf.convert_to_pdf.delay") as convert,
        patch("app.tasks.process_document.process_document.delay") as process,
    ):
        response = client.post(
            path,
            data={"source": "scanner", "idempotency_key": "test:office"},
            files={"file": (filename, b"PK\x03\x04example", mime)},
        )
    assert response.status_code == 415
    assert response.json()["detail"] == CONVERSION_REQUIRED
    convert.assert_not_called()
    process.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.integration
def test_office_url_is_refused_before_download(client: TestClient) -> None:
    """A known Office extension needs no remote lookup beyond the URL safety check."""
    with (
        patch.object(settings, "gotenberg_url", ""),
        patch("app.api.url_upload.is_private_ip", return_value=False),
        patch("app.api.url_upload.httpx.AsyncClient.stream") as stream,
    ):
        response = client.post("/api/process-url", json={"url": "https://example.test/contract.docx"})
    assert response.status_code == 415
    assert response.json()["detail"] == CONVERSION_REQUIRED
    stream.assert_not_called()


@pytest.mark.integration
def test_url_upload_checks_remote_mime_before_downloading(client: TestClient) -> None:
    """An extensionless URL can still return an Office document."""
    with (
        patch.object(settings, "gotenberg_url", "  "),
        patch("app.api.url_upload.is_private_ip", return_value=False),
        patch("app.api.url_upload.httpx.AsyncClient.stream") as stream,
        patch("app.api.url_upload.process_document.delay") as process,
    ):
        remote = stream.return_value.__aenter__.return_value
        remote.raise_for_status = Mock()
        remote.headers = {"Content-Type": DOCX}
        response = client.post("/api/process-url", json={"url": "https://example.test/download"})

    assert response.status_code == 415
    assert response.json()["detail"] == CONVERSION_REQUIRED
    remote.aiter_bytes.assert_not_called()
    process.assert_not_called()
