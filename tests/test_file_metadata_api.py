"""Manual metadata edits, review resolution, owner scoping and PDF-only refiling."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentReviewItem, FileProcessingStep, FileRecord, FileShare, TribeMembership
from app.tasks.embed_metadata_into_pdf import embed_metadata_into_pdf
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt
from app.utils.ai_consent import ai_owner_scope

pytestmark = pytest.mark.integration


@pytest.fixture
def document(db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_pdf_path: str) -> FileRecord:
    """A synthetic document in a Tribe with one authenticated owner."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "owner", "email": "other@example.test"})
    processed = tmp_path / "scan.pdf"
    processed.write_bytes(Path(sample_pdf_path).read_bytes())
    record = FileRecord(
        filehash="synthetic",
        file_size=processed.stat().st_size,
        mime_type="application/pdf",
        local_filename=str(tmp_path / "missing.pdf"),
        original_filename="original.pdf",
        processed_file_path=str(processed),
        owner_id="owner",
        tenant_id="test",
        tribe_id="private-tribe",
        ocr_text="test text",
        ai_metadata=json.dumps({"title": "Unknown", "confidence_score": 0, "language": "de"}),
    )
    db_session.add(record)
    db_session.add(TribeMembership(tenant_id="test", tribe_id="private-tribe", user_id="owner"))
    db_session.commit()
    return record


def test_save_merges_and_resolves_pending(
    client: TestClient, db_session: Session, document: FileRecord, tmp_path: Path
) -> None:
    """Only supplied keys change, including in the sidecar used on the file page."""
    sidecar = tmp_path / "scan.json"
    sidecar.write_text('{"title":"Unknown"}', encoding="utf-8")
    pending = DocumentReviewItem(file_id=document.id, reason="low confidence")
    dismissed = DocumentReviewItem(file_id=document.id, reason="earlier", status="dismissed")
    db_session.add_all([pending, dismissed])
    db_session.add(FileProcessingStep(file_id=document.id, step_name="upload_to_dropbox", status="success"))
    db_session.commit()
    url = f"/api/files/{document.id}/metadata"
    response = client.patch(url, json={"title": "  Invoice  ", "filename": "../../x.pdf", "date": "2024-02-29"})
    assert response.status_code == 200
    data = response.json()
    assert data["refile_available"] is True
    metadata = data["metadata"]
    assert metadata["title"] == document.document_title == "Invoice"
    assert metadata["filename"] == "x.pdf"
    assert metadata["date"] == "2024-02-29"
    assert metadata["language"] == "de"
    assert metadata["confidence_score"] == 0
    assert metadata["edited_fields"] == ["date", "filename", "title"]
    assert datetime.fromisoformat(metadata["edited_at"]).tzinfo is not None
    assert json.loads(document.ai_metadata) == metadata
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        **metadata,
        "processed_file_path": document.processed_file_path,
    }
    assert pending.status == "resolved"
    assert pending.resolved_by == "owner"
    assert pending.resolved_at is not None
    assert pending.resolution_note == "edited by hand"
    assert dismissed.status == "dismissed"
    response = client.patch(url, json={"tags": [" bill ", "orders"], "title": ""})
    assert response.status_code == 200
    assert response.json()["metadata"]["edited_fields"] == ["date", "filename", "tags", "title"]
    assert response.json()["metadata"]["tags"] == ["bill", "orders"]
    assert document.document_title == "x.pdf"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"unknown": "test"},
        {"confidence_score": 100},
        {"edited_fields": ["title"]},
        {"title": None},
        {"title": "x" * 301},
        {"title": "abc\x00"},
        {"filename": "x" * 301},
        {"tags": ["x"] * 31},
        {"tags": ["x" * 61]},
        {"tags": "abc"},
        {"date": "2026-02-29"},
        {"date": "20261101"},
        {"date": 123},
    ],
)
def test_invalid_edits_rejected_by_both_routes(
    client: TestClient, db_session: Session, document: FileRecord, body: dict
) -> None:
    """Neither endpoint accepts invalid or privileged values."""
    pending = DocumentReviewItem(file_id=document.id, reason="low confidence")
    db_session.add(pending)
    db_session.commit()
    assert client.patch(f"/api/files/{document.id}/metadata", json=body).status_code == 422
    assert client.post(f"/api/review-queue/{pending.id}/resolve", json={"metadata": body}).status_code == 422
    assert pending.status == "pending"
    assert json.loads(document.ai_metadata)["title"] == "Unknown"


@pytest.mark.parametrize("language,expected", [("de", "de"), ("../outside", "en")])
def test_error_locale_comes_from_catalog(client: TestClient, language: str, expected: str) -> None:
    """Request language preferences can select only a supported catalog entry."""
    with (
        patch("app.api.files.detect_language", return_value=language),
        patch("app.api.files.translate", return_value="missing") as translate,
    ):
        assert client.post("/api/files/999999/refile").status_code == 404
        translate.assert_called_once_with("metadata.not_found", expected)


@pytest.mark.parametrize("role", ["viewer", "foreign", "private"])
def test_non_editors_see_404(
    client: TestClient, db_session: Session, document: FileRecord, role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer, another tenant and a named editor of a now-private file cannot write or refile."""
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "outsider", "is_admin": True})
    if role != "foreign":
        db_session.add(TribeMembership(tenant_id="test", tribe_id="private-tribe", user_id="outsider"))
    if role == "private":
        document.is_private = True
        db_session.add(FileShare(file_id=document.id, owner_id="owner", shared_with_user_id="outsider", role="editor"))
    db_session.commit()
    with patch.object(embed_metadata_into_pdf, "delay") as queue:
        assert client.patch(f"/api/files/{document.id}/metadata", json={"title": "test"}).status_code == 404
        assert client.post(f"/api/files/{document.id}/refile").status_code == 404
        queue.assert_not_called()
    assert "metadataForm(" not in client.get(f"/files/{document.id}/detail").text


def test_shared_editor_can_edit_without_prior_delivery(
    client: TestClient, db_session: Session, document: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit editor share works within the same tenant, even across Tribes."""
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "editor"})
    db_session.add(TribeMembership(tenant_id="test", tribe_id="other-tribe", user_id="editor"))
    db_session.add(FileShare(file_id=document.id, owner_id="owner", shared_with_user_id="editor", role="editor"))
    db_session.add(FileProcessingStep(file_id=document.id, step_name="upload_to_dropbox", status="failure"))
    db_session.commit()
    result = client.patch(f"/api/files/{document.id}/metadata", json={"absender": " New "})
    assert result.status_code == 200
    assert result.json()["metadata"]["absender"] == "New"
    assert result.json()["refile_available"] is False


def test_repair_backup_is_private_during_correction_and_refile(
    client: TestClient, document: FileRecord, db_session: Session
) -> None:
    """Repair history stays in the database even when a correction refreshes the sidecar."""
    private = {
        "text_before_repair": "private source text",
        "text_repair": {"ran": True, "working_copy": ["repair-1-private.pdf", 1, 200, 300]},
        "processing_budget": {"pages": 1, "spent_seconds": 9},
        "scan_cleanup_copy": "temporary.pdf",
    }
    document.ai_metadata = json.dumps({"title": "Original", **private})
    db_session.commit()
    sidecar = Path(document.processed_file_path).with_suffix(".json")
    sidecar.write_text("{}", encoding="utf-8")
    url = f"/api/files/{document.id}"
    response = client.patch(url + "/metadata", json={"title": "Corrected"})
    assert response.status_code == 200
    metadata = response.json()["metadata"]
    assert metadata["title"] == "Corrected" and private.keys().isdisjoint(metadata)
    assert private.keys().isdisjoint(json.loads(sidecar.read_text(encoding="utf-8")))
    with patch.object(embed_metadata_into_pdf, "delay") as embed:
        embed.return_value.id = "refile"
        assert client.post(url + "/refile").status_code == 200
        assert embed.call_args.args[2] == metadata
    db_session.refresh(document)
    assert json.loads(document.ai_metadata) == {**metadata, **private}


def test_refile_uses_stored_values_without_ai_or_ocr(
    client: TestClient, document: FileRecord, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the actual embedding step against a synthetic PDF, with downstream services mocked."""
    monkeypatch.setattr(settings, "auto_translate_enabled", True)
    monkeypatch.setattr(settings, "confidence_review_threshold", 90)
    source = Path(document.processed_file_path)
    content = source.read_bytes()
    file_id = document.id
    response = client.patch(f"/api/files/{file_id}/metadata", json={"filename": "corrected.pdf"})
    metadata = response.json()["metadata"]
    with (
        ai_owner_scope("owner"),
        patch.object(embed_metadata_into_pdf, "delay") as embed,
        patch.object(extract_metadata_with_gpt, "delay") as extract,
        patch("app.tasks.process_with_ocr.process_with_ocr.delay") as ocr,
        patch("app.tasks.embed_metadata_into_pdf.SessionLocal", return_value=db_session),
        patch("app.tasks.embed_metadata_into_pdf.log_task_progress"),
        patch("app.tasks.embed_metadata_into_pdf._dispatch_metadata_updated_webhook"),
        patch("app.utils.meilisearch_client.index_document"),
        patch("app.tasks.translate_to_default_language.translate_to_default_language.delay") as translate,
        patch("app.tasks.embed_metadata_into_pdf.finalize_document_storage.delay") as finalize,
        patch("app.tasks.send_to_all.dispatch_document_destinations") as deliver,
    ):
        embed.return_value.id = "test-refile"
        result = client.post(f"/api/files/{file_id}/refile")
        assert result.status_code == 200
        assert result.json()["task_id"] == "test-refile"
        embed.assert_called_once_with(str(source), "test text", metadata, file_id, refile=True)
        outcome = embed_metadata_into_pdf.__wrapped__(*embed.call_args.args, **embed.call_args.kwargs)
        assert Path(outcome["file"]).name == "corrected.pdf"
        assert source.read_bytes() == content
        deliver.assert_called_once_with(outcome["file"], owner_id="owner", file_id=file_id)
        extract.assert_not_called()
        ocr.assert_not_called()
        translate.assert_not_called()
        finalize.assert_not_called()
    assert db_session.query(DocumentReviewItem).filter_by(file_id=file_id).count() == 0


def test_refile_rejects_missing_or_foreign_paths(
    client: TestClient, db_session: Session, document: FileRecord, sample_pdf_path: str
) -> None:
    """Stay inside the work directory, including when a legacy path refers elsewhere."""
    document.processed_file_path = sample_pdf_path
    db_session.commit()
    with patch.object(embed_metadata_into_pdf, "delay") as embed:
        assert client.post(f"/api/files/{document.id}/refile").status_code == 409
        embed.assert_not_called()


def test_reprocessing_preserves_only_human_corrections(client: TestClient, document: FileRecord) -> None:
    """Suggested fields can change, while human corrections and provenance survive."""
    result = client.patch(f"/api/files/{document.id}/metadata", json={"title": "Manual", "tags": []})
    before = result.json()["metadata"]
    with (
        ai_owner_scope("owner"),
        patch("app.tasks.extract_metadata_with_gpt.log_task_progress"),
        patch("app.tasks.extract_metadata_with_gpt.ai_enabled_for_file", return_value=True),
        patch("app.tasks.extract_metadata_with_gpt.is_ai_provider_configured", return_value=True),
        patch("app.tasks.extract_metadata_with_gpt.get_ai_provider") as provider,
        patch.object(embed_metadata_into_pdf, "delay") as embed,
    ):
        provider.return_value.chat_completion.return_value = json.dumps(
            {"title": "Automatic", "tags": ["invoice"], "document_type": "Invoice", "edited_fields": ["language"]}
        )
        extract_metadata_with_gpt.__wrapped__("scan.pdf", "test text", document.id)
    metadata = embed.call_args.args[2]
    assert metadata["title"] == "Manual"
    assert metadata["tags"] == []
    assert metadata["document_type"] == "Invoice"
    assert metadata["edited_fields"] == ["tags", "title"]
    assert metadata["edited_at"] == before["edited_at"]


def test_detail_form_escapes_values_and_uses_filename_date(
    client: TestClient, document: FileRecord, db_session: Session
) -> None:
    """The Alpine data attribute contains just editable data, safely encoded."""
    document.ai_metadata = json.dumps(
        {"filename": "2026-10-25_Test.pdf", "title": "<script>alert(1)</script>", "internal": "hidden-key"}
    )
    db_session.commit()
    html = client.get(f"/files/{document.id}/detail").text
    assert "metadataForm(" in html
    assert "2026-10-25" in html
    assert "Save and file again" in html
    assert "hidden-key" not in html
    assert "<script>alert(1)</script>" not in html
