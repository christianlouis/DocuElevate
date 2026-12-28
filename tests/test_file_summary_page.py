"""Document summaries show actionable failures only to the authorized user."""

from html import escape
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, FileShare, TribeMembership
from app.utils.pdf_security import ENCRYPTED_PDF_MESSAGE
from app.utils.pdf_unlock import WrongPdfPasswordError

pytestmark = pytest.mark.integration


@pytest.fixture
def document(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FileRecord:
    """Create one synthetic document owned by an authenticated Tribe member."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "allow_file_delete", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "owner"})
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-1.4 test")
    file = FileRecord(
        filehash="summary",
        original_filename="synthetic.pdf",
        original_file_path=str(source),
        local_filename=str(source),
        file_size=20,
        mime_type="application/pdf",
        owner_id="owner",
        tenant_id="test",
        tribe_id="documents",
    )
    db_session.add(file)
    db_session.add(TribeMembership(user_id="owner", tenant_id="test", tribe_id="documents"))
    db_session.commit()
    return file


@pytest.mark.parametrize(
    "error,title,hint",
    [
        (ENCRYPTED_PDF_MESSAGE, "Password-protected PDFs", "Enter the password to unlock it."),
        ("invalid_pdf_stream <script>alert(1)</script>", "Damaged or invalid PDFs", "upload it again"),
        ("parser safety limit", "PDFs too complex to read", "Print them to a new PDF"),
        ("pdf_not_found", "Missing files", "Upload it again"),
        ("a different problem", "Other processing errors", "This step stopped with an error."),
    ],
)
def test_failure_at_top(
    client: TestClient, db_session: Session, document: FileRecord, error: str, title: str, hint: str
) -> None:
    """Processing failures include the shared cause, actionable hint and escaped diagnostic."""
    db_session.add(
        FileProcessingStep(file_id=document.id, step_name="check_text", status="failure", error_message=error)
    )
    db_session.commit()
    response = client.get(f"/files/{document.id}")
    assert response.status_code == 200
    html = response.text
    assert title in html and hint in html
    assert "check_text" in html and escape(error) in html
    assert "<script>alert(1)</script>" not in html
    retry = "Try again" if error == ENCRYPTED_PDF_MESSAGE else "Process again"
    assert html.index(title) < html.index(retry) < html.index("Document details")
    assert ('x-ref="unlockPassword"' in html) == (error == ENCRYPTED_PDF_MESSAGE)
    assert "Download original" in html
    assert "Delete" in html
    for section in ("detail", "process", "annotations"):
        assert f'href="/files/{document.id}/{section}"' in html


@pytest.mark.parametrize("role", ["editor", "viewer"])
def test_shared_file_password_access(
    client: TestClient, db_session: Session, document: FileRecord, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Keep unlock actions off read-only shares and replace old re-upload advice."""
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": role})
    db_session.add(TribeMembership(user_id=role, tenant_id="test", tribe_id="another"))
    db_session.add(FileShare(file_id=document.id, owner_id="owner", shared_with_user_id=role, role=role))
    db_session.add(
        FileProcessingStep(
            file_id=document.id,
            step_name="check_text",
            status="failure",
            error_message="This PDF is password-protected. Upload an unprotected copy.",
        )
    )
    db_session.commit()
    html = client.get(f"/files/{document.id}").text
    assert "Password-protected PDFs" in html and "Upload an unprotected copy" not in html
    assert ('x-ref="unlockPassword"' in html) == (role == "editor")
    assert ("pdf-unlock.js" in html) == (role == "editor")
    with patch("app.api.files.unlock_pdf", side_effect=WrongPdfPasswordError) as decrypt:
        body = {"password": "test"}
        response = client.post(f"/api/files/{document.id}/unlock", json=body)
        if role == "viewer":
            assert "Only the owner or an editor" in html
            assert response.status_code == 404
            decrypt.assert_not_called()
        else:
            decrypt.assert_called_once()
            assert response.status_code == 422 and "Try again" in html
        decrypt.reset_mock()
        assert client.post("/api/files/unlock-batch", json={**body, "file_ids": [document.id]}).status_code == 404
        decrypt.assert_not_called()


def test_edit_details_keeps_list_return(client: TestClient, db_session: Session, document: FileRecord) -> None:
    """The owner can edit the document in place without losing the filtered list link."""
    document.ai_metadata = '{"filename":"2026-10-25_Test.pdf","title":"<script>alert(1)</script>"}'
    db_session.commit()
    html = client.get(f"/files/{document.id}").text
    assert 'data-list-return="Back to the list"' in html
    assert html.count("/static/js/list-return.js") == 1
    assert "Edit details" in html and "Save and file again" in html
    assert "metadataForm(" in html and '"date": "2026-10-25"' in html
    assert "<script>alert(1)</script>" not in html


def test_failed_destinations(client: TestClient, db_session: Session, document: FileRecord) -> None:
    """Retry buttons target only failed upload steps and show escaped provider errors."""
    for name, state, message in (
        ("send_to_all_destinations", "success", None),
        ("upload_to_dropbox", "failure", "Size exceeded <img src=x>"),
        ("upload_to_s3", "failure", "Connection failed"),
        ("upload_to_nextcloud", "success", None),
    ):
        db_session.add(FileProcessingStep(file_id=document.id, step_name=name, status=state, error_message=message))
    db_session.commit()
    html = client.get(f"/files/{document.id}").text
    assert "Delivery incomplete" in html
    assert "Dropbox" in html and "Size exceeded &lt;img src=x&gt;" in html
    assert "Connection failed" in html
    assert html.count("Send again") == 2
    assert 'data-step="upload_to_dropbox"' in html
    assert 'data-step="upload_to_s3"' in html
    assert 'data-step="upload_to_nextcloud"' not in html


def test_editor_can_retry_but_not_delete(
    client: TestClient, db_session: Session, document: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing rights allow processing without granting owner-only deletion."""
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "editor"})
    db_session.add(TribeMembership(user_id="editor", tenant_id="test", tribe_id="another"))
    db_session.add(FileShare(file_id=document.id, owner_id="owner", shared_with_user_id="editor", role="editor"))
    db_session.commit()
    html = client.get(f"/files/{document.id}").text
    assert "Process again" in html
    assert "Edit details" in html and "metadataForm(" in html
    assert "Delete" not in html
    with patch("app.api.files.process_document.delay") as process:
        process.return_value.id = "task"
        assert client.post(f"/api/files/{document.id}/reprocess").status_code == 200
        process.assert_called_once()


def test_viewer_cannot_mutate(
    client: TestClient, db_session: Session, document: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named viewer can read a document but cannot queue processing or delivery."""
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "viewer"})
    db_session.add(TribeMembership(user_id="viewer", tenant_id="test", tribe_id="another"))
    db_session.add(FileShare(file_id=document.id, owner_id="owner", shared_with_user_id="viewer", role="viewer"))
    db_session.add(FileProcessingStep(file_id=document.id, step_name="upload_to_dropbox", status="failure"))
    db_session.commit()
    response = client.get(f"/files/{document.id}")
    assert response.status_code == 200
    assert "Download original" in response.text
    for action in ("Process again", "Send again", "Delete", "Edit details", "metadataForm("):
        assert action not in response.text
    with patch("app.api.files.process_document.delay") as process, patch("app.api.files._queue_upload_retry") as retry:
        for endpoint in ("reprocess", "reprocess-with-cloud-ocr", "retry-subtask?subtask_name=upload_to_dropbox"):
            assert client.post(f"/api/files/{document.id}/{endpoint}").status_code == 404
        process.assert_not_called()
        retry.assert_not_called()


def test_foreign_document_returns_not_found(
    client: TestClient, document: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Foreign IDs have the same generic 404 view as absent IDs."""
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "outsider", "is_admin": True})
    for file_id in (document.id, 999999):
        response = client.get(f"/files/{file_id}")
        assert response.status_code == 404
        assert "Document not found" in response.text
        assert "synthetic.pdf" not in response.text


def test_cloud_ocr_and_delete_availability(
    client: TestClient, document: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cloud OCR respects provider configuration and document consent. Delete respects settings."""
    url = f"/files/{document.id}"
    monkeypatch.setattr(settings, "allow_file_delete", False)
    monkeypatch.setattr(settings, "ocr_providers", "tesseract")
    html = client.get(url).text
    assert "Delete" not in html
    assert "Process again with cloud OCR" not in html
    monkeypatch.setattr(settings, "ocr_providers", "azure")
    with patch("app.utils.ai_consent.ai_enabled_for_file", return_value=True):
        assert "Process again with cloud OCR" in client.get(url).text
    with patch("app.utils.ai_consent.ai_enabled_for_file", return_value=False):
        assert "Process again with cloud OCR" not in client.get(url).text
