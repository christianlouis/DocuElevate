"""Upload service switches on lite and fully configured instances."""

import json
import re
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.utils.allowed_types import ALLOWED_EXTENSIONS, ALLOWED_MIME_TYPES, get_allowed_types_for_categories

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
CONVERSION_REQUIRED = "Office files need the conversion service; upload a PDF or image"


@pytest.mark.integration
@pytest.mark.parametrize("configured", [False, True])
def test_picker_and_queue_agree_on_upload_formats(client: TestClient, configured: bool) -> None:
    """The upload page and the global queue only advertise available formats."""
    with patch.object(settings, "gotenberg_url", "http://gotenberg:3000" if configured else ""):
        response = client.get("/upload")
    assert response.status_code == 200
    html = response.text
    picker = html.split('id="fileInput"', 1)[1].split(">", 1)[0]
    assert "application/pdf" in picker and "image/*" in picker
    assert (DOCX in picker) is configured
    queue = html.split('id="globalUploadQueueFileInput"', 1)[1].split(">", 1)[0]
    assert (".docx" in queue) is configured
    assert ".pdf" in queue and ".jpg" in queue

    mimes, extensions = get_allowed_types_for_categories(["pdf", "images"])
    for key, expected in (
        ("allowedExtensions", ALLOWED_EXTENSIONS if configured else extensions),
        ("allowedMimeTypes", ALLOWED_MIME_TYPES if configured else mimes),
    ):
        match = re.search(rf"{key}:\s*(\[[^\]]*\])", html)
        assert match and set(json.loads(match.group(1))) == expected
    assert (CONVERSION_REQUIRED in html) is not configured


@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "filename", "mime"),
    [
        ("/api/ui-upload", "contract.docx", DOCX),
        ("/api/ui-upload", "contract.DOCX", "application/pdf"),
        ("/api/ui-upload", "renamed.pdf", "application/MSWORD; charset=utf-8"),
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
