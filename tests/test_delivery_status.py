"""Tests for the processing/delivery status split (#1345)."""

from types import SimpleNamespace

import pytest

from app.models import FileProcessingStep, FileRecord
from app.utils.delivery_status import destination_key, is_delivery_step, summarize_steps

PROCESSED = [
    ("create_file_record", "success"),
    ("extract_text", "success"),
    ("extract_metadata_with_gpt", "success"),
    ("embed_metadata_into_pdf", "success"),
    ("finalize_document_storage", "success"),
    ("send_to_all_destinations", "success"),
]


def _steps(pairs, errors=None):
    errors = errors or {}
    return [SimpleNamespace(step_name=name, status=status, error_message=errors.get(name)) for name, status in pairs]


@pytest.mark.unit
class TestSummarizeSteps:
    """Pure status computation."""

    def test_all_delivered(self):
        result = summarize_steps(_steps(PROCESSED + [("upload_to_dropbox", "success"), ("upload_to_s3", "success")]))

        assert result["status"] == "completed"
        assert result["processing_status"] == "completed"
        assert result["delivery_status"] == "delivered"
        assert [d["destination"] for d in result["destinations"]] == ["dropbox", "s3"]
        assert result["has_errors"] is False

    def test_one_destination_failed_is_not_failed(self):
        steps = _steps(
            PROCESSED + [("upload_to_dropbox", "success"), ("upload_to_google_drive", "failure")],
            errors={"upload_to_google_drive": "Storage quota exceeded"},
        )

        result = summarize_steps(steps)

        assert result["status"] == "delivery_incomplete"
        assert result["processing_status"] == "completed"
        assert result["delivery_status"] == "incomplete"
        failed = [d for d in result["destinations"] if d["status"] == "failure"]
        assert failed == [
            {
                "destination": "google_drive",
                "step_name": "upload_to_google_drive",
                "status": "failure",
                "error": "Storage quota exceeded",
                "updated_at": None,
            }
        ]
        # has_errors keeps its old meaning: any failed step.
        assert result["has_errors"] is True

    def test_processing_failed(self):
        steps = _steps([("create_file_record", "success"), ("extract_text", "failure")])

        result = summarize_steps(steps)

        assert result["status"] == "failed"
        assert result["processing_status"] == "failed"
        assert result["delivery_status"] == "none"

    def test_processing_failure_wins_over_delivery_failure(self):
        steps = _steps([("embed_metadata_into_pdf", "failure"), ("upload_to_s3", "failure")])

        assert summarize_steps(steps)["status"] == "failed"

    def test_running_upload_is_processing(self):
        steps = _steps(PROCESSED + [("upload_to_s3", "failure"), ("upload_to_dropbox", "in_progress")])

        result = summarize_steps(steps)

        assert result["status"] == "processing"
        assert result["processing_status"] == "completed"
        assert result["delivery_status"] == "in_progress"

    def test_successful_upload_overrides_failed_queue_step(self):
        steps = _steps(PROCESSED + [("queue_dropbox", "failure"), ("upload_to_dropbox", "success")])

        result = summarize_steps(steps)

        assert result["status"] == "completed"
        assert result["destinations"][0]["status"] == "success"

    def test_failed_queue_step_counts_as_delivery_failure(self):
        steps = _steps(
            PROCESSED + [("queue_dropbox", "failure"), ("upload_to_dropbox", "pending")],
            errors={"queue_dropbox": "broker down"},
        )

        result = summarize_steps(steps)

        assert result["status"] == "delivery_incomplete"
        assert result["destinations"][0]["error"] == "broker down"

    def test_pending_uploads_after_terminal_step_stay_completed(self):
        result = summarize_steps(_steps(PROCESSED + [("upload_to_s3", "pending")]))

        assert result["status"] == "completed"
        assert result["delivery_status"] == "pending"

    def test_no_steps(self):
        result = summarize_steps([])

        assert result["status"] == "pending"
        assert result["delivery_status"] == "none"

    def test_step_helpers(self):
        assert is_delivery_step("upload_to_user_integration_7")
        assert is_delivery_step("queue_s3")
        assert not is_delivery_step("send_to_all_destinations")
        assert destination_key("upload_to_user_integration_7") == "user_integration_7"
        assert destination_key("extract_text") is None


def _make_file(db, filehash, steps, is_duplicate=False):
    record = FileRecord(
        filehash=filehash,
        original_filename=f"{filehash}.pdf",
        local_filename=f"/tmp/{filehash}.pdf",
        file_size=1,
        is_duplicate=is_duplicate,
    )
    db.add(record)
    db.flush()
    for name, status in steps:
        db.add(FileProcessingStep(file_id=record.id, step_name=name, status=status))
    db.commit()
    return record


@pytest.mark.unit
class TestStatusFromDatabase:
    """The list status, detail status, filter and dashboard counters agree."""

    @pytest.fixture
    def files(self, db_session):
        return {
            "delivered": _make_file(db_session, "delivered", PROCESSED + [("upload_to_s3", "success")]),
            "one_failed": _make_file(
                db_session,
                "one_failed",
                PROCESSED + [("upload_to_s3", "success"), ("upload_to_notion", "failure")],
            ),
            "processing_failed": _make_file(db_session, "processing_failed", [("extract_text", "failure")]),
            "duplicate": _make_file(db_session, "duplicate", [], is_duplicate=True),
        }

    def test_list_status(self, db_session, files):
        from app.utils.file_status import get_files_processing_status

        result = get_files_processing_status(db_session, [f.id for f in files.values()])

        assert result[files["delivered"].id]["status"] == "completed"
        assert result[files["one_failed"].id]["status"] == "delivery_incomplete"
        assert result[files["one_failed"].id]["destinations"][0]["destination"] == "notion"
        assert result[files["processing_failed"].id]["status"] == "failed"
        assert result[files["duplicate"].id]["status"] == "duplicate"

    def test_detail_status(self, db_session, files):
        from app.utils.file_status import get_file_processing_status

        assert get_file_processing_status(db_session, files["delivered"].id)["delivery_status"] == "delivered"
        one_failed = get_file_processing_status(db_session, files["one_failed"].id)
        assert one_failed["status"] == "delivery_incomplete"
        assert one_failed["processing_status"] == "completed"
        assert get_file_processing_status(db_session, files["processing_failed"].id)["status"] == "failed"
        assert get_file_processing_status(db_session, files["duplicate"].id)["status"] == "duplicate"

    def test_filters(self, db_session, files):
        from app.utils.file_queries import apply_status_filter

        def hashes(status):
            return {r.filehash for r in apply_status_filter(db_session.query(FileRecord), db_session, status)}

        assert hashes("failed") == {"processing_failed"}
        assert hashes("delivery_incomplete") == {"one_failed"}
        assert hashes("completed") == {"delivered"}
        assert hashes("duplicate") == {"duplicate"}

    def test_queue_counters(self, db_session, files):
        from app.api.queue import _get_db_processing_summary

        summary = _get_db_processing_summary(db_session)

        assert summary["failed"] == 1
        assert summary["delivery_incomplete"] == 1

    def test_api_list_filters_by_destination(self, client, db_session, files):
        response = client.get("/api/files", params={"status": "delivery_incomplete", "storage_provider": "notion"})

        assert response.status_code == 200
        body = response.json()
        assert [f["original_filename"] for f in body["files"]] == ["one_failed.pdf"]
        status = body["files"][0]["processing_status"]
        assert status["status"] == "delivery_incomplete"
        assert status["delivery_status"] == "incomplete"

    def test_files_page_shows_delivery_incomplete(self, client, db_session, files):
        response = client.get("/files", params={"status": "delivery_incomplete"})

        assert response.status_code == 200
        assert "status-delivery_incomplete" in response.text
        assert "Not delivered to: Notion" in response.text
        assert "processing_failed.pdf" not in response.text

    def test_file_pages_say_delivery_incomplete(self, client, db_session, files):
        file_id = files["one_failed"].id

        process_page = client.get(f"/files/{file_id}/process")
        assert process_page.status_code == 200
        assert "Processed, delivery incomplete" in process_page.text

        for path in (f"/files/{file_id}", f"/files/{file_id}/detail"):
            page = client.get(path)
            assert page.status_code == 200
            assert "pill-delivery" in page.text
            assert "pill-failed" not in page.text.split("</style>", 1)[-1]
