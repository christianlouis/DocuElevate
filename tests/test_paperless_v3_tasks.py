"""Delivery to Paperless-ngx 3.x: task format of API 10, SHA-256 checksums, no second copy (#1540).

The task records are recorded from a live Paperless-ngx 3.6.2 (2026-12-21), shortened to the fields we read.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.tasks.upload_to_paperless import (
    _is_duplicate_error,
    file_checksums,
    find_existing_document,
    poll_task_for_document_id,
    read_task_outcome,
    wait_for_document_by_checksum,
)

V10_SUCCESS = {"status": "success", "result_data": {"document_id": 1}, "related_document_ids": [1]}
V9_SUCCESS = {"status": "SUCCESS", "result": "Success. New document id 1 created", "related_document": 1}


def _response(body: object) -> MagicMock:
    response = MagicMock()
    response.json.return_value = body
    return response


@pytest.mark.unit
class TestReadTaskOutcome:
    @pytest.mark.parametrize("task", [V10_SUCCESS, V9_SUCCESS])
    def test_success_in_both_formats(self, task: dict) -> None:
        assert read_task_outcome(task)[:2] == ("success", 1)

    @pytest.mark.parametrize("status", ["pending", "STARTED", None])
    def test_unfinished(self, status: str | None) -> None:
        assert read_task_outcome({"status": status})[0] == "pending"

    def test_failure_message(self) -> None:
        task = {"status": "failure", "result_data": {"error_message": "broken file"}, "related_document_ids": []}
        assert read_task_outcome(task) == ("failure", None, "broken file")

    def test_duplicate_is_recognised(self) -> None:
        state, _, message = read_task_outcome({"status": "failure", "result_data": {"duplicate_of": 7}})
        assert state == "failure"
        assert _is_duplicate_error(message)


@pytest.mark.unit
@patch("app.tasks.upload_to_paperless.time.sleep")
@patch("app.tasks.upload_to_paperless.requests.get")
@patch("app.tasks.upload_to_paperless.settings")
def test_poll_reads_the_api_10_answer(mock_settings: MagicMock, mock_get: MagicMock, _sleep: MagicMock) -> None:
    mock_settings.paperless_host = "https://paperless.example.com"
    mock_settings.paperless_poll_timeout = 30
    mock_get.return_value = _response({"count": 1, "results": [V10_SUCCESS]})
    assert poll_task_for_document_id("task") == 1


@pytest.mark.unit
class TestChecksums:
    def test_sha256_then_md5(self, tmp_path: Path) -> None:
        file = tmp_path / "a.pdf"
        file.write_bytes(b"letter")
        assert file_checksums(str(file)) == (
            hashlib.sha256(b"letter").hexdigest(),
            hashlib.md5(b"letter", usedforsecurity=False).hexdigest(),
        )

    @pytest.mark.parametrize("known", [0, 1])
    def test_existing_document_is_found_in_3x_and_2x(self, tmp_path: Path, known: int) -> None:
        file = tmp_path / "a.pdf"
        file.write_bytes(b"letter")
        stored = file_checksums(str(file))[known]

        def lookup(_host: str, _headers: dict, checksum: str) -> int | None:
            return 5 if checksum == stored else None

        with patch("app.tasks.upload_to_paperless.find_document_by_checksum", side_effect=lookup):
            assert find_existing_document("https://p.example.com", {}, str(file)) == 5
            assert wait_for_document_by_checksum("https://p.example.com", {}, file_checksums(str(file)), [0]) == 5

    def test_failed_lookup_does_not_stop_the_upload(self, tmp_path: Path) -> None:
        file = tmp_path / "a.pdf"
        file.write_bytes(b"letter")
        with patch("app.tasks.upload_to_paperless.requests.get", side_effect=requests.ConnectionError):
            assert find_existing_document("https://p.example.com", {}, str(file)) is None


@pytest.mark.unit
def test_user_destination_does_not_send_a_known_file_again(tmp_path: Path) -> None:
    from app.tasks.upload_to_user_integration import _upload_paperless

    file = tmp_path / "a.pdf"
    file.write_bytes(b"letter")
    with (
        patch("app.tasks.upload_to_paperless.find_document_by_checksum", return_value=5),
        patch("requests.post") as post,
    ):
        result = _upload_paperless(str(file), {"host": "https://p.example.com"}, {"api_token": "t"}, "task")
    assert result["status"] == "Skipped"
    post.assert_not_called()
