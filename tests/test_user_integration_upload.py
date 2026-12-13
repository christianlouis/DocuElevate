"""Unit tests for app/tasks/upload_to_user_integration.py and related helpers."""

import json
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_integration(
    int_id: int = 1,
    int_type=None,
    owner_id: str = "user@example.com",
    name: str = "My Integration",
    config_dict: dict | None = None,
    creds_dict: dict | None = None,
):
    """Build a MagicMock resembling a UserIntegration row."""
    from app.models import IntegrationDirection, IntegrationType

    if int_type is None:
        int_type = IntegrationType.S3
    rec = MagicMock()
    rec.id = int_id
    rec.integration_type = int_type
    rec.owner_id = owner_id
    rec.name = name
    rec.config = json.dumps(config_dict or {})
    rec.credentials = json.dumps(creds_dict or {})  # plain JSON in tests (not encrypted)
    rec.is_active = True
    rec.direction = IntegrationDirection.DESTINATION
    # Prevent last_used_at / last_error from being MagicMock initially
    rec.last_used_at = None
    rec.last_error = None
    return rec


def _run_upload_task(file_path: str, integration_id: int, file_id: int | None = None):
    """Call the upload_to_user_integration task's __wrapped__ function directly."""
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    upload_to_user_integration.request.id = "test-task-id"
    return upload_to_user_integration.__wrapped__(
        file_path=file_path,
        integration_id=integration_id,
        file_id=file_id,
    )


# ---------------------------------------------------------------------------
# Tests for upload_to_user_integration task
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestUploadToUserIntegration:
    """Unit tests for the upload_to_user_integration Celery task."""

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_raises_file_not_found(self, mock_session_local, mock_log_progress):
        """FileNotFoundError is raised when the file does not exist."""
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db

        with pytest.raises(FileNotFoundError):
            _run_upload_task("/nonexistent/file.pdf", integration_id=1)

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_raises_value_error_when_integration_not_found(self, mock_session_local, mock_log_progress, tmp_path):
        """ValueError is raised when the integration record does not exist."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = None

        progress_calls = 0

        def assert_lookup_session_released(*_args, **_kwargs):
            nonlocal progress_calls
            progress_calls += 1
            if progress_calls == 2:
                assert mock_db.close.called

        mock_log_progress.side_effect = assert_lookup_session_released

        with pytest.raises(ValueError, match="not found"):
            _run_upload_task(str(test_file), integration_id=99)

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_skips_imap_source_type(self, mock_session_local, mock_log_progress, tmp_path):
        """Integration types with no registered handler return status='Skipped'."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType

        integration = _make_integration(int_id=2, int_type=IntegrationType.IMAP)

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration

        result = _run_upload_task(str(test_file), integration_id=2)

        assert result["status"] == "Skipped"

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_dispatches_to_correct_handler(self, mock_session_local, mock_log_progress, tmp_path):
        """The correct handler is called for a given integration type."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        integration = _make_integration(
            int_id=3,
            int_type=IntegrationType.S3,
            config_dict={"bucket": "my-bucket", "region": "us-east-1"},
            creds_dict={"access_key_id": "AKI...", "secret_access_key": "secret"},
        )

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration

        mock_handler = MagicMock(return_value={"status": "Completed", "s3_key": "doc.pdf"})

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.S3: mock_handler}):
            result = _run_upload_task(str(test_file), integration_id=3, file_id=42)

        mock_handler.assert_called_once()
        call_args = mock_handler.call_args[0]
        assert call_args[0] == str(test_file)  # file_path
        assert call_args[1]["bucket"] == "my-bucket"  # cfg
        assert call_args[2]["access_key_id"] == "AKI..."  # creds
        assert result["status"] == "Completed"

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_next_job_reads_updated_credentials_without_worker_restart(
        self, mock_session_local, mock_log_progress, tmp_path
    ):
        """Every task invocation reads the integration row again from the database."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        before = _make_integration(
            int_id=33,
            int_type=IntegrationType.S3,
            creds_dict={"access_key_id": "first", "secret_access_key": "secret"},
        )
        after = _make_integration(
            int_id=33,
            int_type=IntegrationType.S3,
            creds_dict={"access_key_id": "second", "secret_access_key": "secret"},
        )
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.side_effect = [before, before, after, after]
        handler = MagicMock(return_value={"status": "Completed"})

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.S3: handler}):
            _run_upload_task(str(test_file), integration_id=33)
            _run_upload_task(str(test_file), integration_id=33)

        assert handler.call_args_list[0].args[2]["access_key_id"] == "first"
        assert handler.call_args_list[1].args[2]["access_key_id"] == "second"

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_persists_last_used_at_on_success(self, mock_session_local, mock_log_progress, tmp_path):
        """On success, last_used_at is updated and last_error is cleared."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        integration = _make_integration(int_id=4, int_type=IntegrationType.S3)
        integration.last_error = "previous error"

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration

        mock_handler = MagicMock(return_value={"status": "Completed"})

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.S3: mock_handler}):
            result = _run_upload_task(str(test_file), integration_id=4, file_id=10)

        assert result["status"] == "Completed"
        assert integration.last_used_at is not None
        assert integration.last_error is None

    @patch("time.sleep")
    @patch("requests.get")
    @patch("requests.post")
    def test_paperless_duplicate_is_terminal_skipped(self, mock_post, mock_get, mock_sleep, tmp_path):
        """Paperless duplicate outcomes do not become another upload retry."""
        from app.tasks.upload_to_user_integration import _upload_paperless

        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")
        post_response = MagicMock()
        post_response.text = '"paperless-task"'
        mock_post.return_value = post_response
        poll_response = MagicMock()
        poll_response.json.return_value = [{"status": "FAILURE", "result": "Not consuming duplicate document"}]
        mock_get.return_value = poll_response

        result = _upload_paperless(
            str(test_file),
            {"host": "https://paperless.example"},
            {"api_token": "token"},
            "task-id",
        )

        assert result == {"status": "Skipped", "reason": "already_exists", "provider": "paperless"}
        mock_post.assert_called_once()
        mock_sleep.assert_called_once()

    @patch("time.sleep")
    @patch("requests.get")
    @patch("requests.post")
    def test_paperless_nonduplicate_failure_is_still_retryable(self, mock_post, mock_get, mock_sleep, tmp_path):
        """Provider failures other than duplicates still escape for task retry handling."""
        from app.tasks.upload_to_user_integration import _upload_paperless

        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")
        post_response = MagicMock()
        post_response.text = '"paperless-task"'
        mock_post.return_value = post_response
        poll_response = MagicMock()
        poll_response.json.return_value = [{"status": "FAILURE", "result": "OCR backend unavailable"}]
        mock_get.return_value = poll_response

        with pytest.raises(RuntimeError, match="Paperless processing failed"):
            _upload_paperless(
                str(test_file),
                {"host": "https://paperless.example"},
                {"api_token": "token"},
                "task-id",
            )

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_skipped_result_records_skipped_progress_without_error(
        self, mock_session_local, mock_log_progress, tmp_path
    ):
        """Terminal provider skips remain distinct from successful uploads."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        integration = _make_integration(int_id=41, int_type=IntegrationType.PAPERLESS)
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration
        mock_handler = MagicMock(return_value={"status": "Skipped", "reason": "already_exists"})

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.PAPERLESS: mock_handler}):
            result = _run_upload_task(str(test_file), integration_id=41, file_id=10)

        assert result["status"] == "Skipped"
        assert integration.last_error is None
        assert any(call.args[2] == "skipped" for call in mock_log_progress.call_args_list)

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_persists_error_and_reraises_on_failure(self, mock_session_local, mock_log_progress, tmp_path):
        """On failure, last_error is persisted on the integration and the exception is re-raised."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        integration = _make_integration(int_id=5, int_type=IntegrationType.DROPBOX)

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration

        mock_handler = MagicMock(side_effect=RuntimeError("Dropbox token expired"))

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.DROPBOX: mock_handler}):
            with pytest.raises(RuntimeError, match="Dropbox token expired"):
                _run_upload_task(str(test_file), integration_id=5, file_id=20)

        assert integration.last_error == "Dropbox token expired"

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_vector_failure_persists_safe_actionable_error(self, mock_session_local, mock_log_progress, tmp_path):
        """Provider internals must not be shown on the user's integration card."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        integration = _make_integration(
            int_id=8,
            int_type=IntegrationType.VECTOR_DATABASE,
            config_dict={"provider": "qdrant"},
        )
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration
        raw_provider_error = "secret provider internals"
        mock_handler = MagicMock(side_effect=RuntimeError(raw_provider_error))

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.VECTOR_DATABASE: mock_handler}):
            with pytest.raises(RuntimeError, match=raw_provider_error):
                _run_upload_task(str(test_file), integration_id=8, file_id=21)

        assert integration.last_error == (
            "Document search indexing failed. Test this integration and verify the AI settings."
        )
        assert raw_provider_error not in integration.last_error

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_invalid_config_json_raises_value_error(self, mock_session_local, mock_log_progress, tmp_path):
        """ValueError is raised when integration.config contains invalid JSON."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType

        integration = _make_integration(int_id=6, int_type=IntegrationType.S3)
        integration.config = "NOT JSON"  # corrupt config

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration

        with pytest.raises(ValueError, match="invalid JSON in config"):
            _run_upload_task(str(test_file), integration_id=6)

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.decrypt_value")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_uses_decrypt_value_for_credentials(self, mock_session_local, mock_decrypt, mock_log_progress, tmp_path):
        """credentials are decrypted using decrypt_value before being parsed as JSON."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        integration = _make_integration(
            int_id=7,
            int_type=IntegrationType.S3,
            config_dict={"bucket": "b", "region": "eu-west-1"},
        )
        # Simulate encrypted credentials stored in DB
        integration.credentials = "enc:encrypted-value"
        # decrypt_value should return plain JSON
        mock_decrypt.return_value = json.dumps({"access_key_id": "AKI...", "secret_access_key": "S"})

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration

        mock_handler = MagicMock(return_value={"status": "Completed"})

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.S3: mock_handler}):
            _run_upload_task(str(test_file), integration_id=7)

        mock_decrypt.assert_called_once_with("enc:encrypted-value")
        # Handler should receive decrypted credentials
        _, _, creds, _ = mock_handler.call_args[0]
        assert creds["access_key_id"] == "AKI..."

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.decrypt_value")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_notion_dispatch_uses_decrypted_credentials_and_file_id(
        self, mock_session_local, mock_decrypt, mock_log_progress, tmp_path
    ):
        """Notion is dispatched with runtime-decrypted credentials and a document link ID."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        integration = _make_integration(int_id=70, int_type=IntegrationType.NOTION)
        integration.credentials = "enc:notion-token"
        mock_decrypt.return_value = json.dumps({"api_token": "notion-secret"})
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration
        mock_handler = MagicMock(return_value={"status": "Completed", "notion_page_id": "page"})

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.NOTION: mock_handler}):
            result = _run_upload_task(str(test_file), integration_id=70, file_id=42)

        assert result["status"] == "Completed"
        mock_decrypt.assert_called_once_with("enc:notion-token")
        mock_handler.assert_called_once_with(
            str(test_file), {}, {"api_token": "notion-secret"}, "test-task-id", file_id=42
        )

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_notion_post_create_recording_failure_is_not_autoretried(
        self, mock_session_local, mock_log_progress, tmp_path
    ):
        """A persistence failure after page creation cannot trigger a duplicate page."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_notion import NotionPageCreationUncertain
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS, upload_to_user_integration

        integration = _make_integration(int_id=71, int_type=IntegrationType.NOTION)
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = integration
        mock_db.commit.side_effect = RuntimeError("database unavailable")
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_handler = MagicMock(return_value={"status": "Completed", "notion_page_id": "page"})

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.NOTION: mock_handler}):
            with pytest.raises(NotionPageCreationUncertain, match="inspect Notion"):
                _run_upload_task(str(test_file), integration_id=71)

        assert NotionPageCreationUncertain in upload_to_user_integration.dont_autoretry_for
        mock_handler.assert_called_once()

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_notion_post_create_progress_failure_is_not_autoretried(
        self, mock_session_local, mock_log_progress, tmp_path
    ):
        """A success-progress failure cannot retry an already created Notion page."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        from app.models import IntegrationType
        from app.tasks.upload_to_notion import NotionPageCreationUncertain
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        integration = _make_integration(int_id=72, int_type=IntegrationType.NOTION)
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = integration
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_handler = MagicMock(return_value={"status": "Completed", "notion_page_id": "page"})
        # The initial progress record succeeds; both subsequent recording attempts fail.
        mock_log_progress.side_effect = [None, RuntimeError("progress unavailable")]

        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.NOTION: mock_handler}):
            with pytest.raises(NotionPageCreationUncertain, match="inspect Notion"):
                _run_upload_task(str(test_file), integration_id=72)

        mock_handler.assert_called_once()


# ---------------------------------------------------------------------------
# Tests for send_to_user_destinations task
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestSendToUserDestinations:
    """Unit tests for the send_to_user_destinations Celery task."""

    def _run_task(self, file_path: str, owner_id: str, file_id: int | None = None):
        """Call the task's __wrapped__ function directly."""
        from app.tasks.send_to_all import send_to_user_destinations

        send_to_user_destinations.request.id = "test-task-id"
        return send_to_user_destinations.__wrapped__(
            file_path=file_path,
            owner_id=owner_id,
            file_id=file_id,
        )

    @patch("app.tasks.send_to_all.log_task_progress")
    @patch("app.tasks.send_to_all.SessionLocal")
    def test_raises_file_not_found(self, mock_session_local, mock_log_progress):
        """FileNotFoundError is raised when file does not exist."""
        with pytest.raises(FileNotFoundError):
            self._run_task("/nonexistent/file.pdf", owner_id="user@example.com")

    @patch("app.tasks.send_to_all.log_task_progress")
    @patch("app.tasks.send_to_all.SessionLocal")
    def test_returns_zero_when_no_integrations(self, mock_session_local, mock_log_progress, tmp_path):
        """Returns queued=0 when there are no active DESTINATION integrations."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF")

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.all.return_value = []

        result = self._run_task(str(test_file), owner_id="nobody@example.com", file_id=1)

        assert result["queued"] == 0
        assert result["status"] == "Queued"

    @patch("app.tasks.send_to_all.log_task_progress")
    @patch("app.tasks.send_to_all.SessionLocal")
    def test_dispatches_one_task_per_integration(self, mock_session_local, mock_log_progress, tmp_path):
        """One upload_to_user_integration.delay call is made per active DESTINATION integration."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF")

        from app.models import IntegrationType

        int1 = _make_integration(int_id=10, int_type=IntegrationType.S3, name="S3 Backup")
        int2 = _make_integration(int_id=11, int_type=IntegrationType.DROPBOX, name="Dropbox")

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.all.return_value = [int1, int2]

        mock_celery_task = MagicMock()
        mock_celery_task.delay.return_value = MagicMock(id="celery-task-id")

        # The lazy import inside send_to_user_destinations uses:
        # "from app.tasks.upload_to_user_integration import upload_to_user_integration"
        # We must patch at the source module so the local import picks up the mock.
        with patch(
            "app.tasks.upload_to_user_integration.upload_to_user_integration",
            mock_celery_task,
        ):
            result = self._run_task(str(test_file), owner_id="user@example.com", file_id=99)

        assert result["queued"] == 2
        assert mock_celery_task.delay.call_count == 2
        # Verify correct arguments
        mock_celery_task.delay.assert_any_call(str(test_file), 10, 99)
        mock_celery_task.delay.assert_any_call(str(test_file), 11, 99)

    @patch("app.tasks.send_to_all.log_task_progress")
    @patch("app.tasks.send_to_all.SessionLocal")
    def test_continues_on_individual_dispatch_failure(self, mock_session_local, mock_log_progress, tmp_path):
        """If queuing one integration fails, the others are still queued."""
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF")

        from app.models import IntegrationType

        int1 = _make_integration(int_id=20, int_type=IntegrationType.S3, name="S3")
        int2 = _make_integration(int_id=21, int_type=IntegrationType.DROPBOX, name="Dropbox")

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.all.return_value = [int1, int2]

        mock_celery_task = MagicMock()
        # First call fails, second succeeds
        mock_celery_task.delay.side_effect = [RuntimeError("connection refused"), MagicMock(id="ok")]

        with patch(
            "app.tasks.upload_to_user_integration.upload_to_user_integration",
            mock_celery_task,
        ):
            result = self._run_task(str(test_file), owner_id="user@example.com", file_id=50)

        # Only 1 successfully queued (the second one)
        assert result["queued"] == 1
        assert "integration_20_error" in result["tasks"]


# ---------------------------------------------------------------------------
# Tests for get_user_destination_count helper
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestGetUserDestinationCount:
    """Unit tests for the get_user_destination_count helper function."""

    @patch("app.tasks.send_to_all.SessionLocal")
    def test_returns_count_from_db(self, mock_session_local):
        """Returns the number of active DESTINATION integrations for an owner."""
        from app.tasks.send_to_all import get_user_destination_count

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.count.return_value = 3

        assert get_user_destination_count("user@example.com") == 3

    @patch("app.tasks.send_to_all.SessionLocal")
    def test_returns_zero_when_no_integrations(self, mock_session_local):
        """Returns 0 when no active DESTINATION integrations are configured."""
        from app.tasks.send_to_all import get_user_destination_count

        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.count.return_value = 0

        assert get_user_destination_count("empty@example.com") == 0


@pytest.mark.unit
class TestDestinationLinkRecording:
    """Successful uploads store a link to the document at the destination."""

    def _run(self, tmp_path, handler_result, int_type):
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")
        integration = _make_integration(int_id=7, int_type=int_type)
        with (
            patch("app.tasks.upload_to_user_integration.log_task_progress"),
            patch("app.tasks.upload_to_user_integration.SessionLocal") as mock_session_local,
            patch("app.tasks.upload_to_user_integration.record_destination_link") as mock_record,
            patch.dict(_UPLOAD_HANDLERS, {int_type: MagicMock(return_value=handler_result)}),
        ):
            mock_db = MagicMock()
            mock_session_local.return_value.__enter__.return_value = mock_db
            mock_db.query.return_value.filter.return_value.first.return_value = integration
            _run_upload_task(str(test_file), integration_id=7, file_id=99)
        return mock_record

    def test_success_records_link(self, tmp_path):
        from app.models import IntegrationType

        result = {"status": "Completed", "web_link": "https://drive.google.com/file/d/x/view"}
        mock_record = self._run(tmp_path, result, IntegrationType.GOOGLE_DRIVE)
        mock_record.assert_called_once_with(99, "user_integration_7", "https://drive.google.com/file/d/x/view")

    def test_skipped_does_not_record_link(self, tmp_path):
        from app.models import IntegrationType

        mock_record = self._run(tmp_path, {"status": "Skipped"}, IntegrationType.PAPERLESS)
        mock_record.assert_not_called()


@pytest.mark.unit
class TestDriveItemWebUrl:
    def test_returns_web_url_on_final_chunk(self):
        from app.tasks.upload_to_user_integration import _drive_item_web_url

        resp = MagicMock(status_code=201)
        resp.json.return_value = {"webUrl": "https://onedrive.live.com/x"}
        assert _drive_item_web_url(resp) == "https://onedrive.live.com/x"

    def test_ignores_intermediate_and_bad_bodies(self):
        from app.tasks.upload_to_user_integration import _drive_item_web_url

        assert _drive_item_web_url(MagicMock(status_code=202)) is None
        bad = MagicMock(status_code=200)
        bad.json.side_effect = ValueError("no json")
        assert _drive_item_web_url(bad) is None
        listy = MagicMock(status_code=200)
        listy.json.return_value = ["x"]
        assert _drive_item_web_url(listy) is None
