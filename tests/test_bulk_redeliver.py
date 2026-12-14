"""Tests for POST /api/files/bulk-redeliver (#1347)."""

from unittest.mock import Mock, patch

import pytest

from app.models import FileProcessingStep, FileRecord


def _file(db, tmp_path, name: str, **kwargs) -> FileRecord:
    processed = tmp_path / f"{name}.pdf"
    processed.write_bytes(b"%PDF-1.4 processed")
    record = FileRecord(
        filehash=f"hash-{name}",
        original_filename=f"{name}.pdf",
        local_filename=str(processed),
        processed_file_path=str(processed),
        file_size=18,
        mime_type="application/pdf",
        **kwargs,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def _step(db, file_id: int, name: str, status: str) -> None:
    db.add(FileProcessingStep(file_id=file_id, step_name=name, status=status))
    db.commit()


@pytest.mark.unit
class TestBulkRedeliver:
    @patch("app.tasks.process_document.process_document.delay")
    @patch("app.tasks.process_with_ocr.process_with_ocr.delay")
    @patch("app.tasks.upload_to_paperless.upload_to_paperless.delay")
    @patch("app.tasks.upload_to_dropbox.upload_to_dropbox.delay")
    def test_queues_only_failed_uploads_and_no_processing(
        self, dropbox_delay, paperless_delay, ocr_delay, process_delay, client, db_session, tmp_path
    ):
        dropbox_delay.return_value = Mock(id="t-dropbox")
        paperless_delay.return_value = Mock(id="t-paperless")
        a = _file(db_session, tmp_path, "a")
        b = _file(db_session, tmp_path, "b")
        _step(db_session, a.id, "upload_to_dropbox", "failure")
        _step(db_session, a.id, "upload_to_paperless", "success")
        _step(db_session, a.id, "extract_metadata_with_gpt", "failure")
        _step(db_session, b.id, "upload_to_dropbox", "failure")

        response = client.post("/api/files/bulk-redeliver", json={"file_ids": [a.id, b.id]})

        assert response.status_code == 200, response.text
        data = response.json()
        assert sorted((q["file_id"], q["destination"]) for q in data["queued"]) == [
            (a.id, "upload_to_dropbox"),
            (b.id, "upload_to_dropbox"),
        ]
        assert dropbox_delay.call_count == 2
        paperless_delay.assert_not_called()
        ocr_delay.assert_not_called()
        process_delay.assert_not_called()

    @patch("app.tasks.upload_to_dropbox.upload_to_dropbox.delay")
    def test_running_twice_does_not_queue_twice(self, dropbox_delay, client, db_session, tmp_path):
        dropbox_delay.return_value = Mock(id="t1")
        a = _file(db_session, tmp_path, "a")
        _step(db_session, a.id, "upload_to_dropbox", "failure")

        first = client.post("/api/files/bulk-redeliver", json={"file_ids": [a.id]}).json()
        second = client.post("/api/files/bulk-redeliver", json={"file_ids": [a.id]}).json()

        assert len(first["queued"]) == 1
        assert second["queued"] == []
        assert dropbox_delay.call_count == 1
        step = db_session.query(FileProcessingStep).filter_by(file_id=a.id, step_name="upload_to_dropbox").one()
        db_session.refresh(step)
        assert step.status == "pending"

    @patch("app.tasks.upload_to_dropbox.upload_to_dropbox.delay")
    @patch("app.tasks.upload_to_nextcloud.upload_to_nextcloud.delay")
    def test_destination_filter(self, nextcloud_delay, dropbox_delay, client, db_session, tmp_path):
        nextcloud_delay.return_value = Mock(id="t-nc")
        a = _file(db_session, tmp_path, "a")
        _step(db_session, a.id, "upload_to_dropbox", "failure")
        _step(db_session, a.id, "upload_to_nextcloud", "failure")

        response = client.post("/api/files/bulk-redeliver", json={"destination": "upload_to_nextcloud"})

        assert [q["destination"] for q in response.json()["queued"]] == ["upload_to_nextcloud"]
        dropbox_delay.assert_not_called()

    def test_requires_selection_or_filter(self, client):
        assert client.post("/api/files/bulk-redeliver", json={}).status_code == 400

    def test_rejects_non_upload_destination(self, client):
        response = client.post("/api/files/bulk-redeliver", json={"destination": "process_with_ocr"})
        assert response.status_code == 400

    @patch("app.tasks.upload_to_dropbox.upload_to_dropbox.delay")
    def test_missing_processed_file_is_reported(self, dropbox_delay, client, db_session, tmp_path):
        a = _file(db_session, tmp_path, "a")
        a.processed_file_path = str(tmp_path / "gone.pdf")
        db_session.commit()
        _step(db_session, a.id, "upload_to_dropbox", "failure")

        with patch("app.config.settings.workdir", str(tmp_path)):
            data = client.post("/api/files/bulk-redeliver", json={"file_ids": [a.id]}).json()

        assert data["queued"] == []
        assert data["errors"][0]["destination"] == "upload_to_dropbox"
        dropbox_delay.assert_not_called()
