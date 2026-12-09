"""Tests for the Paperless task-status polling schedule."""

from unittest.mock import MagicMock, patch

import pytest

from app.tasks.upload_to_paperless import (
    POLL_INTERVAL_SEC,
    POLL_MAX_INTERVAL_SEC,
    paperless_poll_delays,
    poll_task_for_document_id,
)


@pytest.mark.unit
class TestPaperlessPollDelays:
    def test_default_budget_is_five_minutes_with_backoff(self):
        with patch("app.tasks.upload_to_paperless.settings") as mock_settings:
            mock_settings.paperless_poll_timeout = 300
            delays = paperless_poll_delays()

        assert sum(delays) == pytest.approx(300)
        assert delays[:10] == [POLL_INTERVAL_SEC] * 10
        assert max(delays) == POLL_MAX_INTERVAL_SEC
        assert delays[10] > POLL_INTERVAL_SEC
        assert len(delays) < 30

    def test_explicit_budget_is_respected(self):
        assert sum(paperless_poll_delays(30)) == pytest.approx(30)
        assert sum(paperless_poll_delays(800)) == pytest.approx(800)

    @pytest.mark.parametrize("bad", ["not-a-number", object(), 0, -5])
    def test_invalid_budget_falls_back_to_default(self, bad):
        assert sum(paperless_poll_delays(bad)) == pytest.approx(300)

    def test_fits_inside_upload_task_time_limit(self):
        from app.tasks.retry_config import UploadTaskWithRetry

        assert sum(paperless_poll_delays(800)) < UploadTaskWithRetry.soft_time_limit


@pytest.mark.unit
@patch("app.tasks.upload_to_paperless.time.sleep")
@patch("app.tasks.upload_to_paperless.requests.get")
@patch("app.tasks.upload_to_paperless.settings")
def test_slow_paperless_task_succeeds_after_a_minute(mock_settings, mock_get, mock_sleep):
    """A document that takes longer than the old 30-second window is no longer failed."""
    mock_settings.paperless_host = "http://paperless:8000"
    mock_settings.paperless_ngx_api_token = "token"
    mock_settings.http_request_timeout = 30
    mock_settings.paperless_poll_timeout = 300

    pending = MagicMock()
    pending.json.return_value = [{"status": "STARTED"}]
    done = MagicMock()
    done.json.return_value = [{"status": "SUCCESS", "related_document": "77"}]
    mock_get.side_effect = [pending] * 14 + [done]

    assert poll_task_for_document_id("task") == 77
    waited = sum(call.args[0] for call in mock_sleep.call_args_list)
    assert waited > 30


@pytest.mark.unit
def test_user_integration_paperless_waits_with_backoff():
    """The per-user Paperless upload uses the same schedule and reports the waited time on timeout."""
    from app.tasks.upload_to_user_integration import _upload_paperless

    post = MagicMock(text='"abc"')
    pending = MagicMock()
    pending.json.return_value = [{"status": "STARTED"}]
    with (
        patch("requests.post", return_value=post),
        patch("requests.get", return_value=pending),
        patch("time.sleep") as mock_sleep,
        patch("app.tasks.upload_to_paperless.paperless_poll_delays", return_value=[3.0, 3.0, 4.5]),
        patch("builtins.open", MagicMock()),
        patch("os.path.exists", return_value=False),
    ):
        with pytest.raises(TimeoutError, match="within 10 seconds"):
            _upload_paperless("/tmp/doc.pdf", {"host": "http://p"}, {"api_token": "t"}, "task")

    assert [c.args[0] for c in mock_sleep.call_args_list] == [3.0, 3.0, 4.5]
