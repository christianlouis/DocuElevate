"""Tests for the size-aware Paperless upload timeout and the duplicate check after a read timeout (#1350)."""

import hashlib
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests

from app.tasks.upload_to_paperless import (
    file_md5,
    find_document_by_checksum,
    paperless_upload_timeout,
    upload_to_paperless,
    wait_for_document_by_checksum,
)

MB = 1024 * 1024


@pytest.mark.unit
class TestPaperlessUploadTimeout:
    """The read timeout grows with the file size between a floor and a ceiling."""

    @patch("app.tasks.upload_to_paperless.settings")
    def test_small_file_uses_http_request_timeout_floor(self, mock_settings):
        mock_settings.http_request_timeout = 120
        mock_settings.paperless_upload_timeout_max = 900
        connect, read = paperless_upload_timeout(1 * MB)
        assert connect == 15.0
        assert read == 120.0

    @patch("app.tasks.upload_to_paperless.settings")
    def test_large_file_scales_with_size(self, mock_settings):
        mock_settings.http_request_timeout = 120
        mock_settings.paperless_upload_timeout_max = 900
        _, read = paperless_upload_timeout(200 * MB)
        assert read == 60 + 200 * 2

    @patch("app.tasks.upload_to_paperless.settings")
    def test_ceiling_caps_read_timeout(self, mock_settings):
        mock_settings.http_request_timeout = 120
        mock_settings.paperless_upload_timeout_max = 300
        _, read = paperless_upload_timeout(2000 * MB)
        assert read == 300.0

    @patch("app.tasks.upload_to_paperless.settings")
    def test_floor_never_exceeds_ceiling(self, mock_settings):
        mock_settings.http_request_timeout = 600
        mock_settings.paperless_upload_timeout_max = 200
        _, read = paperless_upload_timeout(0)
        assert read == 200.0

    @patch("app.tasks.upload_to_paperless.settings")
    def test_unknown_size_and_invalid_settings_fall_back(self, mock_settings):
        mock_settings.http_request_timeout = MagicMock()
        mock_settings.paperless_upload_timeout_max = "not-a-number"
        _, read = paperless_upload_timeout(None)
        assert read == 120.0


@pytest.mark.unit
class TestChecksumLookup:
    """Paperless stores the MD5 of the original as ``checksum``."""

    def test_file_md5_matches_hashlib(self, tmp_path):
        path = tmp_path / "a.pdf"
        path.write_bytes(b"%PDF-1.4 hello")
        assert file_md5(str(path)) == hashlib.md5(b"%PDF-1.4 hello").hexdigest()  # noqa: S324

    @patch("app.tasks.upload_to_paperless.requests.get")
    def test_find_document_returns_id(self, mock_get):
        mock_get.return_value = Mock(json=Mock(return_value={"results": [{"id": 7}]}), raise_for_status=Mock())
        assert find_document_by_checksum("https://p.example/", {"Authorization": "Token x"}, "abc") == 7
        url = mock_get.call_args.args[0]
        assert url == "https://p.example/api/documents/"
        assert mock_get.call_args.kwargs["params"]["checksum__iexact"] == "abc"

    @patch("app.tasks.upload_to_paperless.requests.get")
    def test_find_document_returns_none_when_missing(self, mock_get):
        mock_get.return_value = Mock(json=Mock(return_value={"results": []}), raise_for_status=Mock())
        assert find_document_by_checksum("https://p.example", {}, "abc") is None

    @patch("app.tasks.upload_to_paperless.time.sleep")
    @patch("app.tasks.upload_to_paperless.find_document_by_checksum")
    def test_wait_returns_when_document_appears(self, mock_find, mock_sleep):
        mock_find.side_effect = [None, requests.exceptions.ConnectionError("down"), 9]
        assert wait_for_document_by_checksum("https://p", {}, "abc", delays=[1, 1, 1, 1]) == 9
        assert mock_find.call_count == 3

    @patch("app.tasks.upload_to_paperless.time.sleep")
    @patch("app.tasks.upload_to_paperless.find_document_by_checksum", return_value=None)
    def test_wait_gives_up_after_budget(self, mock_find, mock_sleep):
        assert wait_for_document_by_checksum("https://p", {}, "abc", delays=[1, 1]) is None
        assert mock_find.call_count == 2


def _settings(mock_settings):
    mock_settings.paperless_host = "http://paperless:8000"
    mock_settings.paperless_ngx_api_token = "test-token"
    mock_settings.http_request_timeout = 120
    mock_settings.paperless_upload_timeout_max = 900
    mock_settings.paperless_custom_fields_mapping = None
    mock_settings.paperless_custom_field_absender = None


@pytest.mark.unit
class TestGlobalPaperlessTaskTimeout:
    """The global Paperless task passes the size-aware timeout and checks before retrying."""

    @patch("app.tasks.upload_to_paperless.poll_task_for_document_id", return_value=42)
    @patch("app.tasks.upload_to_paperless.requests.post")
    @patch("app.tasks.upload_to_paperless.settings")
    @patch("app.tasks.upload_to_paperless.log_task_progress")
    def test_post_uses_connect_and_read_timeout(self, mock_log, mock_settings, mock_post, mock_poll, tmp_path):
        _settings(mock_settings)
        test_file = tmp_path / "big.pdf"
        test_file.write_bytes(b"%PDF" + b"0" * (3 * MB))
        mock_post.return_value = Mock(text='"task-1"', raise_for_status=Mock())

        result = upload_to_paperless.apply(args=[str(test_file)]).get()

        assert result["paperless_document_id"] == 42
        assert mock_post.call_args.kwargs["timeout"] == (15.0, 120.0)

    @patch("app.tasks.upload_to_paperless.poll_task_for_document_id")
    @patch("app.tasks.upload_to_paperless.wait_for_document_by_checksum", return_value=55)
    @patch("app.tasks.upload_to_paperless.requests.post", side_effect=requests.exceptions.ReadTimeout("slow"))
    @patch("app.tasks.upload_to_paperless.settings")
    @patch("app.tasks.upload_to_paperless.log_task_progress")
    def test_read_timeout_with_document_present_completes(
        self, mock_log, mock_settings, mock_post, mock_wait, mock_poll, tmp_path
    ):
        _settings(mock_settings)
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"%PDF-1.4 body")

        result = upload_to_paperless.apply(args=[str(test_file)]).get()

        assert result["status"] == "Completed"
        assert result["paperless_document_id"] == 55
        mock_post.assert_called_once()
        mock_poll.assert_not_called()
        assert mock_wait.call_args.args[2] == (
            hashlib.sha256(b"%PDF-1.4 body").hexdigest(),
            hashlib.md5(b"%PDF-1.4 body").hexdigest(),  # noqa: S324
        )

    @patch("app.tasks.upload_to_paperless.wait_for_document_by_checksum", return_value=None)
    @patch("app.tasks.upload_to_paperless.requests.post", side_effect=requests.exceptions.ReadTimeout("slow"))
    @patch("app.tasks.upload_to_paperless.settings")
    @patch("app.tasks.upload_to_paperless.log_task_progress")
    def test_read_timeout_without_document_raises_for_retry(
        self, mock_log, mock_settings, mock_post, mock_wait, tmp_path
    ):
        _settings(mock_settings)
        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"%PDF-1.4 body")

        with pytest.raises(requests.exceptions.ReadTimeout):
            upload_to_paperless.__wrapped__(str(test_file), file_id=1)
        mock_wait.assert_called_once()


@pytest.mark.unit
class TestUserIntegrationPaperlessTimeout:
    """Per-user Paperless integrations use the same timeout and duplicate check."""

    @patch("app.tasks.upload_to_paperless.wait_for_document_by_checksum", return_value=77)
    @patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow"))
    def test_read_timeout_with_document_present_completes(self, mock_post, mock_wait, tmp_path):
        from app.tasks.upload_to_user_integration import _upload_paperless

        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        result = _upload_paperless(str(test_file), {"host": "https://paperless.example"}, {"api_token": "t"}, "tid")

        assert result == {
            "status": "Completed",
            "paperless_host": "https://paperless.example",
            "paperless_document_id": 77,
        }
        assert isinstance(mock_post.call_args.kwargs["timeout"], tuple)

    @patch("app.tasks.upload_to_paperless.wait_for_document_by_checksum", return_value=None)
    @patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow"))
    def test_read_timeout_without_document_raises(self, mock_post, mock_wait, tmp_path):
        from app.tasks.upload_to_user_integration import _upload_paperless

        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"PDF content")

        with pytest.raises(requests.exceptions.ReadTimeout):
            _upload_paperless(str(test_file), {"host": "https://paperless.example"}, {"api_token": "t"}, "tid")
