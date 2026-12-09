"""Manual reprocess paths fall back to the immutable original when the tmp copy is gone."""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.models import FileRecord


def _record(db_session, original: str | None, local: str | None) -> FileRecord:
    record = FileRecord(
        filehash=f"hash-{original}-{local}",
        original_filename="doc.pdf",
        local_filename=local,
        original_file_path=original,
        file_size=10,
        mime_type="application/pdf",
    )
    db_session.add(record)
    db_session.commit()
    db_session.refresh(record)
    return record


@pytest.fixture
def original_pdf(tmp_path):
    path = tmp_path / "original" / "doc.pdf"
    path.parent.mkdir()
    path.write_bytes(b"%PDF-1.4\n%%EOF")
    return str(path)


@pytest.mark.integration
class TestReprocessOriginalFallback:
    @patch("app.api.files.process_document")
    def test_single_reprocess_uses_original(self, mock_pd, client: TestClient, db_session, original_pdf):
        mock_pd.delay.return_value = MagicMock(id="t1")
        record = _record(db_session, original_pdf, "/nonexistent/tmp/doc.pdf")

        response = client.post(f"/api/files/{record.id}/reprocess")

        assert response.status_code == 200
        assert mock_pd.delay.call_args.args[0] == original_pdf

    @patch("app.api.files.process_document")
    def test_bulk_reprocess_uses_original(self, mock_pd, client: TestClient, db_session, original_pdf):
        mock_pd.delay.return_value = MagicMock(id="t2")
        record = _record(db_session, original_pdf, "/nonexistent/tmp/doc.pdf")
        missing = _record(db_session, "/nonexistent/original/x.pdf", "/nonexistent/tmp/x.pdf")

        response = client.post("/api/files/bulk-reprocess", json=[record.id, missing.id])

        assert response.status_code == 200
        data = response.json()
        assert [f["file_id"] for f in data["processed_files"]] == [record.id]
        assert [e["file_id"] for e in data["errors"]] == [missing.id]
        mock_pd.delay.assert_called_once_with(original_pdf, file_id=record.id)

    @patch("app.api.files.process_document")
    def test_retry_process_document_uses_original(self, mock_pd, client: TestClient, db_session, original_pdf):
        mock_pd.delay.return_value = MagicMock(id="t3")
        record = _record(db_session, original_pdf, "/nonexistent/tmp/doc.pdf")

        response = client.post(f"/api/files/{record.id}/retry-subtask?subtask_name=process_document")

        assert response.status_code == 200
        assert mock_pd.delay.call_args.args[0] == original_pdf

    def test_single_reprocess_fails_when_both_missing(self, client: TestClient, db_session):
        record = _record(db_session, "/nonexistent/original/doc.pdf", "/nonexistent/tmp/doc.pdf")

        response = client.post(f"/api/files/{record.id}/reprocess")

        assert response.status_code == 400
        assert "not found on disk" in response.json()["detail"].lower()
