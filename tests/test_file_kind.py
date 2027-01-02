"""The real type of a file is found by its content, shown, and decides how the file becomes a PDF."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, TribeMembership
from app.tasks.convert_to_pdf import convert_to_pdf
from app.utils import file_kind
from app.utils.failure_reasons import Reason
from app.utils.file_kind import conversion_extension, detect_content_type, kind_label
from app.utils.pdf_security import NOT_A_PDF_MESSAGE
from app.utils.stuck_documents import processing_problem

_WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _zip(**files: str) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        for name, text in files.items():
            archive.writestr(name.replace("__", "/"), text)
    return target.getvalue()


def _image(kind: str) -> bytes:
    target = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(target, kind)
    return target.getvalue()


_DOCX = _zip(**{"[Content_Types].xml": "<Types/>", "word__document.xml": "<w/>"})

CONTENTS = {
    "pdf": (b"%PDF-1.4\n1 0 obj", "application/pdf"),
    "pdf after junk": (b"\r\n\r\n%PDF-1.4\n", "application/pdf"),
    "pdf without its first line": (b"12 0 obj\n<< /Type /Page >>\nendobj\n", "application/pdf"),
    "encoded pdf": (b"JVBERi0xLjQKMSAwIG9iag==", "application/pdf"),
    "web page": (b"<!DOCTYPE html><html><body>404</body></html>", "text/html"),
    "part of a mail": (b"<div>Hello <b>you</b></div>", "text/html"),
    "error of a storage": (b'<?xml version="1.0"?><Error><Code>AccessDenied</Code></Error>', "application/xml"),
    "text": ("Kursliste für Anfänger\n1. Übung\n".encode(), "text/plain"),
    "old Windows text": ("Kursliste für Anfänger, viele Grüße aus Köln\n".encode("cp1252"), "text/plain"),
    "Apple helper": (b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        ", "application/applefile"),
    "InDesign": (bytes.fromhex("0606edf5d81d46e5bd31efe7fe74b71d") + b"DOCUMENT", "application/x-indesign"),
    "word": (_DOCX, _WORD),
    "zip": (_zip(**{"letter.txt": "x"}), "application/zip"),
    "broken zip": (b"PK\x03\x04document", "application/zip"),
    "old word": (
        bytes.fromhex("d0cf11e0a1b11ae1") + bytes(600) + "WordDocument".encode("utf-16-le"),
        "application/msword",
    ),
    "rtf": (b"{\\rtf1 Hello}", "application/rtf"),
    "png": (_image("PNG"), "image/png"),
    "webp": (_image("WEBP"), "image/webp"),
    "empty": (b"", None),
    "noise": (bytes(range(128, 256)) * 4 + b"\x00\x01", None),
}


@pytest.mark.unit
@pytest.mark.parametrize("name", CONTENTS)
def test_type_comes_from_the_content(tmp_path: Path, name: str) -> None:
    content, expected = CONTENTS[name]
    path = tmp_path / "file.pdf"
    path.write_bytes(content)
    assert detect_content_type(str(path)) == expected


@pytest.mark.unit
def test_what_is_converted() -> None:
    assert conversion_extension(_WORD) == ".docx"
    assert conversion_extension("image/webp") == ".webp"
    assert conversion_extension("text/html") is None
    assert conversion_extension("text/html", requested=True) == ".html"
    for mime_type in ("application/applefile", "application/zip", "application/xml", "application/pdf", None):
        assert conversion_extension(mime_type, requested=True) is None
    assert kind_label("text/html", "de") == "Webseite (text/html)"
    assert kind_label("audio/mpeg", "de") == "audio/mpeg"
    assert all(kind_label(mime_type, "en") != mime_type for mime_type in file_kind._LABELS)


@pytest.fixture
def document(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FileRecord:
    """A web page that arrived as a PDF, owned by Alice, and stopped as such."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    source = tmp_path / "letter.pdf"
    source.write_bytes(CONTENTS["web page"][0])
    record = FileRecord(
        filehash="kind",
        original_filename="letter.pdf",
        original_file_path=str(source),
        local_filename=str(source),
        file_size=44,
        mime_type="text/html",
        owner_id="alice",
        tenant_id="test",
        tribe_id="documents",
    )
    db_session.add(record)
    db_session.add(TribeMembership(user_id="alice", tenant_id="test", tribe_id="documents"))
    db_session.flush()
    db_session.add(
        FileProcessingStep(file_id=record.id, step_name="check_text", status="failure", error_message=NOT_A_PDF_MESSAGE)
    )
    db_session.commit()
    return record


@pytest.mark.integration
def test_page_names_the_type_and_offers_the_conversion(client: TestClient, document: FileRecord) -> None:
    html = client.get(f"/files/{document.id}").text
    assert "Actual content: Web page (text/html)" in html
    assert "Convert to PDF" in html


@pytest.mark.integration
def test_page_offers_nothing_for_a_helper_file(client: TestClient, db_session: Session, document: FileRecord) -> None:
    document.mime_type = "application/applefile"
    db_session.commit()
    html = client.get(f"/files/{document.id}").text
    assert "Apple helper file without the document (application/applefile)" in html
    assert "Convert to PDF" not in html


@pytest.mark.integration
def test_request_reaches_the_worker(client: TestClient, document: FileRecord) -> None:
    with patch("app.api.files.process_document.delay") as delay:
        delay.return_value.id = "task"
        response = client.post(f"/api/files/{document.id}/reprocess", json={"convert_content": True})
    assert response.status_code == 200, response.text
    assert delay.call_args.kwargs["convert_content"] is True


@pytest.mark.integration
def test_list_of_stuck_documents_offers_the_conversion(db_session: Session, document: FileRecord) -> None:
    def problem(quality: dict[str, bool]) -> dict[str, Any]:
        return processing_problem(document, Reason("wrong_type"), quality, "en")

    offered = problem({"ai_allowed": True})
    assert [way["key"] for way in offered["ways"]] == ["upload", "convert", "trash"]
    assert offered["ways"][1]["send"]["body"] == {"convert_content": True}
    assert "Actual content: Web page (text/html)" in offered["notes"]
    # The server would refuse it while AI is switched off.
    assert [way["key"] for way in problem({"ai_allowed": False})["ways"]] == ["upload", "trash"]
    document.mime_type = "application/zip"
    assert [way["key"] for way in problem({"ai_allowed": True})["ways"]] == ["upload", "trash"]


@pytest.mark.integration
def test_request_is_refused_without_usable_content(client: TestClient, document: FileRecord) -> None:
    Path(document.original_file_path).write_bytes(CONTENTS["Apple helper"][0])
    response = client.post(f"/api/files/{document.id}/reprocess", json={"convert_content": True})
    assert response.status_code == 409


@pytest.mark.integration
def test_request_of_someone_else_is_refused(
    client: TestClient, document: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "mallory"})
    response = client.post(f"/api/files/{document.id}/reprocess", json={"convert_content": True})
    assert response.status_code in (403, 404)


@pytest.mark.unit
@pytest.mark.parametrize(("name", "sent_as"), [("text", ".txt"), ("web page", "index.html"), ("webp", None)])
def test_converter_finds_the_type_of_a_file_without_an_extension(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, sent_as: str | None
) -> None:
    """Gotenberg goes by the extension, and it does not know WebP at all."""
    monkeypatch.setattr(settings, "gotenberg_url", "http://gotenberg")
    path = tmp_path / "upload"
    path.write_bytes(CONTENTS[name][0])
    with (
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.process_document.delay") as processed,
        patch("app.tasks.convert_to_pdf.requests.post", return_value=Mock(status_code=200, content=b"%PDF-")) as post,
    ):
        convert_to_pdf.run(str(path), "message", file_id=1)
    processed.assert_called_once()
    if sent_as is None:
        post.assert_not_called()
    else:
        assert sent_as in str(post.call_args.kwargs["files"])
