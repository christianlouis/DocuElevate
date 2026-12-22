from threading import Event
from unittest.mock import MagicMock, patch

import pytest

import app.utils.settings_sync
from app.utils.settings_sync import (
    SETTINGS_VERSION_KEY,
    notify_settings_updated,
    register_settings_reload_signal,
)


@pytest.mark.integration
def test_fresh_client_learns_settings_version_on_first_poll(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A previous client's version cannot cause a background reload during fixture writes."""
    sync = app.utils.settings_sync
    redis = MagicMock()
    redis.from_url.return_value.get.return_value = b"current"
    monkeypatch.setattr(sync, "redis", redis)
    monkeypatch.setattr(sync, "_last_seen_version", "previous")
    first_poll = Event()
    seen: list[tuple[str, bool]] = []
    poll = sync.reload_api_settings_if_stale

    def observe_poll() -> bool:
        initial = sync._last_seen_version
        changed = poll()
        seen.append((initial, changed))
        first_poll.set()
        return changed

    monkeypatch.setattr(sync, "reload_api_settings_if_stale", observe_poll)
    request.getfixturevalue("client")
    assert first_poll.wait(timeout=5)
    assert seen[0] == ("", False)
    assert sync._last_seen_version == "current"


@pytest.fixture
def reset_last_seen_version():
    """Reset the global variable before and after tests."""
    app.utils.settings_sync._last_seen_version = ""
    yield
    app.utils.settings_sync._last_seen_version = ""


@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db")
@patch("app.utils.ocr_language_manager.ensure_ocr_languages_async")
@patch("app.utils.settings_sync.time.time", return_value=12345.0)
def test_notify_settings_updated_success(mock_time, mock_ensure_ocr, mock_reload, mock_redis):
    # Setup mock redis instance
    mock_redis_instance = MagicMock()
    mock_redis.return_value = mock_redis_instance

    notify_settings_updated()

    # Verify redis calls
    mock_redis.assert_called_once()
    mock_redis_instance.set.assert_called_once_with(SETTINGS_VERSION_KEY, "12345.0")

    # Verify other calls
    mock_reload.assert_called_once()
    mock_ensure_ocr.assert_called_once()


@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db")
@patch("app.utils.ocr_language_manager.ensure_ocr_languages_async")
def test_notify_settings_updated_redis_failure(mock_ensure_ocr, mock_reload, mock_redis, caplog):
    # Setup mock redis to fail
    mock_redis.side_effect = Exception("Redis connection failed")

    notify_settings_updated()

    # Verification: should continue and call reload and ocr despite redis failure
    mock_reload.assert_called_once()
    mock_ensure_ocr.assert_called_once()
    assert "Could not publish settings update to Redis: Redis connection failed" in caplog.text


@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db")
@patch("app.utils.ocr_language_manager.ensure_ocr_languages_async")
def test_notify_settings_updated_reload_failure(mock_ensure_ocr, mock_reload, mock_redis, caplog):
    # Setup reload to fail
    mock_reload.side_effect = Exception("Reload failed")

    mock_redis_instance = MagicMock()
    mock_redis.return_value = mock_redis_instance

    notify_settings_updated()

    # Verification: redis should be called, reload fails, ocr should still be called
    mock_redis_instance.set.assert_called_once()
    mock_ensure_ocr.assert_called_once()
    assert "Could not reload in-process settings: Reload failed" in caplog.text


@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db")
@patch("app.utils.ocr_language_manager.ensure_ocr_languages_async")
def test_notify_settings_updated_ocr_failure(mock_ensure_ocr, mock_reload, mock_redis, caplog):
    # Setup ocr check to fail
    mock_ensure_ocr.side_effect = Exception("OCR check failed")

    mock_redis_instance = MagicMock()
    mock_redis.return_value = mock_redis_instance

    notify_settings_updated()

    # Verification: all should be called, ocr failure logged
    mock_redis_instance.set.assert_called_once()
    mock_reload.assert_called_once()
    assert "Could not schedule OCR language check: OCR check failed" in caplog.text


@patch("app.utils.settings_sync.task_prerun.connect")
def test_register_settings_reload_signal(mock_connect):
    register_settings_reload_signal()
    # It should register a signal with task_prerun
    mock_connect.assert_called_once_with(weak=False)


@patch("app.utils.settings_sync.task_prerun.connect")
@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db")
@patch("app.utils.ocr_language_manager.ensure_ocr_languages_async")
def test_reload_if_stale_new_version(mock_ensure_ocr, mock_reload, mock_redis, mock_connect, reset_last_seen_version):
    # Capture the registered callback
    mock_decorator = MagicMock()
    mock_connect.return_value = mock_decorator

    register_settings_reload_signal()

    mock_connect.assert_called_once_with(weak=False)
    # Get the callback function
    callback = mock_decorator.call_args[0][0]

    # Setup redis to return a new version
    mock_redis_instance = MagicMock()
    mock_redis_instance.get.return_value = b"new_version"
    mock_redis.return_value = mock_redis_instance

    # Initial state check
    assert app.utils.settings_sync._last_seen_version == ""

    # Call the callback
    callback(sender="test")

    # Verification
    mock_redis_instance.get.assert_called_once_with(SETTINGS_VERSION_KEY)
    mock_reload.assert_called_once()
    mock_ensure_ocr.assert_called_once()
    assert app.utils.settings_sync._last_seen_version == "new_version"


@patch("app.utils.settings_sync.task_prerun.connect")
@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db")
@patch("app.utils.ocr_language_manager.ensure_ocr_languages_async")
def test_reload_if_stale_same_version(mock_ensure_ocr, mock_reload, mock_redis, mock_connect, reset_last_seen_version):
    # Set initial state
    app.utils.settings_sync._last_seen_version = "existing_version"

    mock_decorator = MagicMock()
    mock_connect.return_value = mock_decorator
    register_settings_reload_signal()
    callback = mock_decorator.call_args[0][0]

    # Setup redis to return the SAME version
    mock_redis_instance = MagicMock()
    mock_redis_instance.get.return_value = b"existing_version"
    mock_redis.return_value = mock_redis_instance

    # Call the callback
    callback(sender="test")

    # Verification
    mock_redis_instance.get.assert_called_once_with(SETTINGS_VERSION_KEY)
    # Should NOT reload or check OCR
    mock_reload.assert_not_called()
    mock_ensure_ocr.assert_not_called()
    assert app.utils.settings_sync._last_seen_version == "existing_version"


@patch("app.utils.settings_sync.task_prerun.connect")
@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db")
def test_reload_if_stale_redis_error(mock_reload, mock_redis, mock_connect, reset_last_seen_version, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    mock_decorator = MagicMock()
    mock_connect.return_value = mock_decorator
    register_settings_reload_signal()
    callback = mock_decorator.call_args[0][0]

    # Setup redis to fail
    mock_redis.side_effect = Exception("Redis error")

    # Call the callback
    callback(sender="test")

    # Verification
    mock_reload.assert_called_once()
    assert "reloaded worker settings from the database: Redis error" in caplog.text


@patch("app.utils.settings_sync.task_prerun.connect")
@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db")
@patch("app.utils.ocr_language_manager.ensure_ocr_languages_async")
def test_reload_if_stale_ocr_error(
    mock_ensure_ocr, mock_reload, mock_redis, mock_connect, reset_last_seen_version, caplog
):
    mock_decorator = MagicMock()
    mock_connect.return_value = mock_decorator
    register_settings_reload_signal()
    callback = mock_decorator.call_args[0][0]

    # Setup redis to return a new version
    mock_redis_instance = MagicMock()
    mock_redis_instance.get.return_value = b"new_version"
    mock_redis.return_value = mock_redis_instance

    # Setup OCR check to fail
    mock_ensure_ocr.side_effect = Exception("OCR error")

    # Call the callback
    callback(sender="test")

    # Verification
    mock_reload.assert_called_once()
    mock_ensure_ocr.assert_called_once()
    assert "Could not schedule OCR language check on worker: OCR error" in caplog.text
    assert app.utils.settings_sync._last_seen_version == "new_version"


@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db", return_value=True)
@patch("app.auth.refresh_social_providers")
def test_api_reload_skips_first_check_then_reloads_on_change(
    mock_refresh, mock_reload, mock_redis, reset_last_seen_version
):
    """Another replica's save must reach this API process without a restart."""
    from app.utils.settings_sync import reload_api_settings_if_stale

    mock_redis.return_value.get.return_value = b"1.0"
    assert reload_api_settings_if_stale() is False  # start-up: only remember
    mock_reload.assert_not_called()

    assert reload_api_settings_if_stale() is False  # unchanged
    mock_reload.assert_not_called()

    mock_redis.return_value.get.return_value = b"2.0"
    assert reload_api_settings_if_stale() is True
    mock_reload.assert_called_once()
    mock_refresh.assert_called_once()
    assert app.utils.settings_sync._last_seen_version == "2.0"


@patch("app.utils.settings_sync.redis.from_url", side_effect=ConnectionError("down"))
@patch("app.utils.config_loader.reload_settings_from_db")
def test_api_reload_tolerates_redis_outage(mock_reload, mock_redis, reset_last_seen_version):
    from app.utils.settings_sync import reload_api_settings_if_stale

    assert reload_api_settings_if_stale() is False
    mock_reload.assert_not_called()


@patch("app.utils.settings_sync.redis.from_url")
@patch("app.utils.config_loader.reload_settings_from_db", return_value=True)
@patch("app.utils.ocr_language_manager.ensure_ocr_languages_async")
@patch("app.utils.settings_sync.time.time", return_value=777.0)
def test_notify_marks_own_version_as_seen(mock_time, mock_ocr, mock_reload, mock_redis, reset_last_seen_version):
    from app.utils.settings_sync import reload_api_settings_if_stale

    notify_settings_updated()
    mock_reload.reset_mock()
    mock_redis.return_value.get.return_value = b"777.0"
    assert reload_api_settings_if_stale() is False
    mock_reload.assert_not_called()


@pytest.mark.unit
class TestStartupSettings:
    """Workers and beat load the saved settings when they start."""

    @pytest.fixture(autouse=True)
    def _version(self, reset_last_seen_version):
        yield

    def test_loads_database_and_remembers_version(self):
        with (
            patch("app.utils.settings_sync.redis.from_url") as from_url,
            patch("app.utils.config_loader.reload_settings_from_db", return_value=True) as reload_db,
        ):
            from_url.return_value.get.return_value = b"7.0"
            assert app.utils.settings_sync.load_startup_settings() is True
        reload_db.assert_called_once()
        assert app.utils.settings_sync._last_seen_version == "7.0"

    def test_loads_database_when_redis_is_empty_or_down(self):
        for redis_get in ({"return_value": None}, {"side_effect": ConnectionError("down")}):
            with (
                patch("app.utils.settings_sync.redis.from_url") as from_url,
                patch("app.utils.config_loader.reload_settings_from_db", return_value=True) as reload_db,
            ):
                from_url.return_value.get.configure_mock(**redis_get)
                assert app.utils.settings_sync.load_startup_settings() is True
            reload_db.assert_called_once()
            assert app.utils.settings_sync._last_seen_version == ""

    def test_failed_load_is_retried_before_the_next_task(self):
        with (
            patch("app.utils.settings_sync.redis.from_url") as from_url,
            patch("app.utils.config_loader.reload_settings_from_db", return_value=False),
        ):
            from_url.return_value.get.return_value = b"7.0"
            assert app.utils.settings_sync.load_startup_settings() is False
        assert app.utils.settings_sync._last_seen_version == ""


@pytest.mark.unit
def test_beat_schedule_uses_the_saved_uptime_kuma_url(monkeypatch):
    """A URL that exists only in the database is enough to schedule the ping."""
    import importlib

    from app.config import settings

    monkeypatch.setattr(settings, "uptime_kuma_url", None)

    def from_database(target) -> bool:
        target.uptime_kuma_url = "https://kuma.example.com/api/push/test"
        return True

    with (
        patch("app.tasks.check_credentials.check_credentials.apply_async"),
        patch("app.utils.config_loader.reload_settings_from_db", side_effect=from_database),
        patch("app.utils.settings_sync.redis.from_url") as from_url,
    ):
        from_url.return_value.get.return_value = None
        import app.celery_worker as worker

        importlib.reload(worker)
        assert "ping-uptime-kuma" in worker.celery.conf.beat_schedule
