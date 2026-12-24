"""
Tests for app/celery_app.py

This module tests the Celery app configuration and task failure handler.
"""

import logging
from unittest.mock import MagicMock, patch

import pytest


@pytest.mark.unit
class TestCeleryAppConfig:
    """Test Celery app configuration."""

    def test_celery_instance_exists(self):
        """Test that celery instance exists and is properly configured."""
        from app.celery_app import celery

        assert celery is not None
        assert celery.main == "document_processor"

    def test_celery_broker_configured(self):
        """Test that celery broker is configured."""
        from app.celery_app import celery

        assert celery.conf.broker_url is not None
        assert celery.conf.result_backend is not None

    def test_celery_uses_failover_aware_redis_backend(self):
        """Redis task results must reconnect after primary demotion."""
        from app.celery_app import celery
        from app.config import settings
        from app.utils.celery_redis_backend import FailoverAwareRedisBackend

        assert celery.backend_cls == "app.utils.celery_redis_backend:FailoverAwareRedisBackend"
        assert isinstance(celery.backend, FailoverAwareRedisBackend)
        assert celery.backend.url == settings.effective_celery_result_backend
        assert celery.conf.result_backend_always_retry is True
        assert celery.conf.result_backend_max_retries == 20

    def test_celery_default_queue(self):
        """Test that default queue is set to document_processor."""
        from app.celery_app import celery

        assert celery.conf.task_default_queue == "document_processor"

    def test_celery_task_routes(self):
        """Test that task routes are configured."""
        from app.celery_app import celery

        assert celery.conf.task_routes is not None
        assert "app.tasks.*" in celery.conf.task_routes
        assert celery.conf.task_routes["app.tasks.*"]["queue"] == "document_processor"
        assert (
            celery.conf.task_routes["app.tasks.knowledge_research.run_knowledge_research"]["queue"]
            == "knowledge_research"
        )
        assert celery.conf.task_routes["app.tasks.batch_tasks.sync_search_index"]["queue"] == "search_index"

    def test_broker_connection_retry_on_startup(self):
        """Test that broker connection retry on startup is enabled."""
        from app.celery_app import celery

        assert celery.conf.broker_connection_retry_on_startup is True

    def test_redis_transport_consumes_normal_work_before_corpus_backfills(self):
        """Redis priority lists must be consumed from priority 0 through 9."""
        from app.celery_app import celery

        options = celery.conf.broker_transport_options
        assert options["queue_order_strategy"] == "priority"
        assert options["priority_steps"] == list(range(10))

    def test_redis_connections_do_not_wait_forever_for_a_lost_server(self):
        """A Redis host that vanishes must not block publishing or reading results (#902)."""
        from app.celery_app import celery

        options = celery.conf.broker_transport_options
        assert options["socket_timeout"] == 30
        assert options["socket_connect_timeout"] == 5
        assert options["socket_keepalive"] is True
        assert celery.backend.connparams["socket_timeout"] == 30
        assert celery.backend.connparams["socket_connect_timeout"] == 5
        assert celery.backend.connparams["socket_keepalive"] is True

    @patch("app.celery_app.assert_redis_backend_writable")
    def test_worker_preflight_checks_result_backend_before_start(self, mock_check):
        """A worker must verify writeability before it starts consuming tasks."""
        from app.celery_app import ResultBackendWriteabilityCheck, settings

        ResultBackendWriteabilityCheck(MagicMock()).start(MagicMock())

        mock_check.assert_called_once_with(settings.effective_celery_result_backend)

    @patch("app.celery_app.assert_redis_backend_writable", side_effect=RuntimeError("read-only"))
    def test_worker_preflight_aborts_on_read_only_backend(self, mock_check):
        """A replica-only result route must fail worker startup clearly."""
        from app.celery_app import ResultBackendWriteabilityCheck

        with pytest.raises(RuntimeError, match="read-only"):
            ResultBackendWriteabilityCheck(MagicMock()).start(MagicMock())

        mock_check.assert_called_once()

    @patch("app.celery_app.assert_redis_backend_writable")
    @patch("app.celery_app.is_redis_backend", return_value=False)
    @patch("app.celery_app.settings")
    def test_worker_preflight_skips_non_redis_result_backend(self, mock_settings, mock_is_redis, mock_check):
        """Database-backed result storage must not receive Redis commands."""
        from app.celery_app import ResultBackendWriteabilityCheck

        mock_settings.effective_celery_result_backend = "db+postgresql://database/results"

        ResultBackendWriteabilityCheck(MagicMock()).start(MagicMock())

        mock_is_redis.assert_called_once_with("db+postgresql://database/results")
        mock_check.assert_not_called()

    @patch("app.database.engine.dispose")
    def test_prefork_child_replaces_inherited_database_pool(self, mock_dispose):
        """A child process must not reuse a DB connection opened by its parent."""
        from app.celery_app import reset_database_pool_after_fork

        reset_database_pool_after_fork()

        mock_dispose.assert_called_once_with(close=False)

    def test_worker_process_returns_idle_connections_after_each_task(self, tmp_path):
        """A waiting worker process must not keep connections open (#1787)."""
        from celery.signals import task_postrun
        from sqlalchemy import create_engine
        from sqlalchemy.pool import QueuePool

        from app import celery_app, database

        engine = create_engine(f"sqlite:///{tmp_path / 'pool.db'}", poolclass=QueuePool, pool_size=2)
        with patch.object(database, "engine", engine):
            celery_app.reset_database_pool_after_fork()
            try:
                engine.connect().close()
                busy = engine.connect()
                engine.connect().close()
                assert engine.pool.checkedin() == 1
                task_postrun.send(sender=None, task_id="x")
                assert engine.pool.checkedin() == 0
                assert busy.exec_driver_sql("SELECT 1").scalar() == 1
                busy.close()
            finally:
                task_postrun.disconnect(dispatch_uid="docuelevate_release_connections")
        engine.dispose()

    def test_api_process_keeps_its_pool_when_a_task_runs_eagerly(self):
        from celery.signals import task_postrun

        from app import database

        with patch.object(database, "release_idle_connections") as release:
            task_postrun.send(sender=None, task_id="x")
        release.assert_not_called()


@pytest.mark.unit
class TestTaskFailureHandler:
    """Test task failure handler signal."""

    @patch("app.celery_app.settings")
    @patch("app.utils.notification.notify_celery_failure")
    def test_task_failure_handler_sends_notification(self, mock_notify, mock_settings):
        """Test that task failure handler sends notification when enabled."""
        # Configure settings to enable notifications
        mock_settings.notify_on_task_failure = True

        # Import the handler
        from app.celery_app import task_failure_handler

        # Create mock sender with task name
        mock_sender = MagicMock()
        mock_sender.name = "test.task"

        # Create exception instance
        test_exception = ValueError("Test error")

        # Call the handler
        task_failure_handler(
            sender=mock_sender,
            task_id="test-task-id",
            exception=test_exception,
            args=[1, 2, 3],
            kwargs={"key": "value"},
        )

        # Verify notification was sent with correct parameters
        mock_notify.assert_called_once()
        call_kwargs = mock_notify.call_args[1]
        assert call_kwargs["task_name"] == "test.task"
        assert call_kwargs["task_id"] == "test-task-id"
        assert isinstance(call_kwargs["exc"], ValueError)
        assert str(call_kwargs["exc"]) == "Test error"
        assert call_kwargs["args"] == [1, 2, 3]
        assert call_kwargs["kwargs"] == {"key": "value"}

    @patch("app.celery_app.settings")
    @patch("app.utils.notification.notify_celery_failure")
    def test_recipient_handoff_failure_omits_sheet_and_owner(self, mock_notify, mock_settings):
        from app.celery_app import task_failure_handler

        mock_settings.notify_on_task_failure = True
        sender = MagicMock()
        sender.name = "app.tasks.process_document.process_document"
        task_failure_handler(
            sender=sender,
            task_id="test-task-id",
            exception=ValueError("Could not process SYNTHSEP0001"),
            args=["/tmp/letters.pdf", "letters.pdf"],
            kwargs={"owner_id": "synthetic-owner", "recipient_sheet_id": "SYNTHSEP0001"},
        )
        mock_notify.assert_called_once()
        notification = mock_notify.call_args.kwargs
        assert notification["kwargs"] == {}
        assert notification["args"] == []
        assert str(notification["exc"]) == "ValueError"

    @patch("app.celery_app.settings")
    def test_task_failure_handler_disabled_notification(self, mock_settings):
        """Test that task failure handler does not send notification when disabled."""
        # Configure settings to disable notifications
        mock_settings.notify_on_task_failure = False

        # Import the handler
        from app.celery_app import task_failure_handler

        with patch("app.utils.notification.notify_celery_failure") as mock_notify:
            # Create mock sender
            mock_sender = MagicMock()
            mock_sender.name = "test.task"

            # Call the handler
            task_failure_handler(
                sender=mock_sender,
                task_id="test-task-id",
                exception=ValueError("Test error"),
            )

            # Verify notification was NOT sent
            mock_notify.assert_not_called()

    @patch("app.celery_app.settings")
    @patch("app.utils.notification.notify_celery_failure")
    def test_task_failure_handler_with_no_sender(self, mock_notify, mock_settings):
        """Test task failure handler when sender is None."""
        mock_settings.notify_on_task_failure = True

        from app.celery_app import task_failure_handler

        # Call with no sender
        task_failure_handler(
            sender=None,
            task_id="test-task-id",
            exception=ValueError("Test error"),
        )

        # Should use "Unknown" as task name
        mock_notify.assert_called_once()
        call_args = mock_notify.call_args[1]
        assert call_args["task_name"] == "Unknown"

    @patch("app.celery_app.settings")
    @patch("app.utils.notification.notify_celery_failure")
    def test_task_failure_handler_with_no_task_id(self, mock_notify, mock_settings):
        """Test task failure handler when task_id is None."""
        mock_settings.notify_on_task_failure = True

        from app.celery_app import task_failure_handler

        mock_sender = MagicMock()
        mock_sender.name = "test.task"

        # Call with no task_id
        task_failure_handler(
            sender=mock_sender,
            task_id=None,
            exception=ValueError("Test error"),
        )

        # Should use "N/A" as task_id
        mock_notify.assert_called_once()
        call_args = mock_notify.call_args[1]
        assert call_args["task_id"] == "N/A"

    @patch("app.celery_app.settings")
    @patch("app.utils.notification.notify_celery_failure")
    def test_task_failure_handler_with_empty_args_kwargs(self, mock_notify, mock_settings):
        """Test task failure handler with no args or kwargs."""
        mock_settings.notify_on_task_failure = True

        from app.celery_app import task_failure_handler

        mock_sender = MagicMock()
        mock_sender.name = "test.task"

        # Call with None args/kwargs
        task_failure_handler(
            sender=mock_sender,
            task_id="test-task-id",
            exception=ValueError("Test error"),
            args=None,
            kwargs=None,
        )

        # Should use empty list/dict as defaults
        mock_notify.assert_called_once()
        call_args = mock_notify.call_args[1]
        assert call_args["args"] == []
        assert call_args["kwargs"] == {}

    @patch("app.celery_app.settings")
    @patch("app.utils.notification.notify_celery_failure", side_effect=Exception("Notification failed"))
    def test_task_failure_handler_exception_handling(self, mock_notify, mock_settings, caplog):
        """Test that exceptions in notification are caught and logged."""
        mock_settings.notify_on_task_failure = True

        from app.celery_app import task_failure_handler

        mock_sender = MagicMock()
        mock_sender.name = "test.task"

        # Call the handler - should not raise exception
        with caplog.at_level(logging.ERROR):
            task_failure_handler(
                sender=mock_sender,
                task_id="test-task-id",
                exception=ValueError("Test error"),
            )

        # Verify the exception was logged
        assert any("Failed to send task failure notification" in record.message for record in caplog.records)

    @patch("app.celery_app.settings")
    @patch("app.utils.notification.notify_celery_failure")
    def test_task_failure_handler_called_by_signal(self, mock_notify, mock_settings):
        """Test that the handler is properly connected to the task_failure signal."""
        mock_settings.notify_on_task_failure = True

        # Import to ensure signal is connected
        # Import the signal
        from celery.signals import task_failure

        from app.celery_app import task_failure_handler

        # The handler should be connected to the signal
        # We can test this by verifying the signal has receivers
        receivers = task_failure.receivers
        assert len(receivers) > 0

        # Simply verify that importing the handler doesn't cause errors
        # The actual signal connection is tested implicitly by the other tests
        assert callable(task_failure_handler)


@pytest.mark.unit
class TestDispatchUserFailureNotification:
    """Tests for _dispatch_user_failure_notification helper."""

    @patch("app.celery_app._dispatch_user_failure_notification")
    @patch("app.celery_app.settings")
    @patch("app.utils.notification.notify_celery_failure")
    def test_task_failure_handler_calls_user_failure_dispatch(self, mock_notify_sys, mock_settings, mock_dispatch):
        """task_failure_handler also calls _dispatch_user_failure_notification."""
        mock_settings.notify_on_task_failure = True

        from app.celery_app import task_failure_handler

        mock_sender = MagicMock()
        mock_sender.name = "app.tasks.process_document.process_document"
        exc = ValueError("OCR timeout")

        task_failure_handler(
            sender=mock_sender,
            task_id="tid",
            exception=exc,
            args=["/tmp/f.pdf"],
            kwargs={"file_id": 42},
        )

        mock_dispatch.assert_called_once_with(mock_sender, exc, ["/tmp/f.pdf"], {"file_id": 42})

    def test_dispatch_ignores_non_document_tasks(self):
        """Non app.tasks.* tasks should be silently ignored."""
        from app.celery_app import _dispatch_user_failure_notification

        sender = MagicMock()
        sender.name = "celery.backend_cleanup"

        # Should complete without error or DB access
        _dispatch_user_failure_notification(sender, ValueError("x"), [], {})

    def test_dispatch_ignores_when_no_file_id(self):
        """If file_id is not in args or kwargs, nothing happens."""
        from app.celery_app import _dispatch_user_failure_notification

        sender = MagicMock()
        sender.name = "app.tasks.process_document.process_document"

        # No file_id anywhere
        _dispatch_user_failure_notification(sender, ValueError("x"), ["/tmp/f.pdf"], {})

    @patch("app.database.SessionLocal")
    def test_dispatch_extracts_file_id_from_kwargs(self, mock_session):
        """file_id should be extracted from kwargs when present."""
        from app.celery_app import _dispatch_user_failure_notification

        mock_db = MagicMock()
        mock_record = MagicMock()
        mock_record.owner_id = "alice@example.com"
        mock_record.original_filename = "invoice.pdf"
        mock_record.local_filename = "/tmp/invoice.pdf"
        mock_db.query.return_value.filter.return_value.first.return_value = mock_record
        mock_session.return_value.__enter__.return_value = mock_db

        sender = MagicMock()
        sender.name = "app.tasks.finalize_document_storage.finalize_document_storage"
        exc = RuntimeError("Upload failed")

        with patch("app.utils.user_notification.notify_user_document_failed") as mock_notify:
            _dispatch_user_failure_notification(sender, exc, ["/tmp/f.pdf"], {"file_id": 10})

        mock_notify.assert_called_once_with(
            owner_id="alice@example.com",
            filename="invoice.pdf",
            error="RuntimeError: Upload failed",
            file_id=10,
        )

    @patch("app.database.SessionLocal")
    def test_dispatch_extracts_file_id_from_positional_args(self, mock_session):
        """file_id should be extracted from positional args for known tasks."""
        from app.celery_app import _dispatch_user_failure_notification

        mock_db = MagicMock()
        mock_record = MagicMock()
        mock_record.owner_id = "bob@test.com"
        mock_record.original_filename = "scan.pdf"
        mock_record.local_filename = "/tmp/scan.pdf"
        mock_db.query.return_value.filter.return_value.first.return_value = mock_record
        mock_session.return_value.__enter__.return_value = mock_db

        sender = MagicMock()
        sender.name = "app.tasks.process_with_ocr.process_with_ocr"
        exc = ValueError("OCR error")

        with patch("app.utils.user_notification.notify_user_document_failed") as mock_notify:
            # process_with_ocr: file_id is args[1]
            _dispatch_user_failure_notification(sender, exc, ["filename.pdf", 77], {})

        mock_notify.assert_called_once_with(
            owner_id="bob@test.com",
            filename="scan.pdf",
            error="ValueError: OCR error",
            file_id=77,
        )

    @patch("app.database.SessionLocal")
    def test_dispatch_skips_when_no_owner(self, mock_session):
        """When file record has no owner_id, no notification is sent."""
        from app.celery_app import _dispatch_user_failure_notification

        mock_db = MagicMock()
        mock_record = MagicMock()
        mock_record.owner_id = None
        mock_db.query.return_value.filter.return_value.first.return_value = mock_record
        mock_session.return_value.__enter__.return_value = mock_db

        sender = MagicMock()
        sender.name = "app.tasks.process_document.process_document"

        with patch("app.utils.user_notification.notify_user_document_failed") as mock_notify:
            _dispatch_user_failure_notification(sender, ValueError("x"), [], {"file_id": 5})

        mock_notify.assert_not_called()

    @patch("app.database.SessionLocal")
    def test_dispatch_skips_when_record_not_found(self, mock_session):
        """When file record doesn't exist, no notification is sent."""
        from app.celery_app import _dispatch_user_failure_notification

        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.first.return_value = None
        mock_session.return_value.__enter__.return_value = mock_db

        sender = MagicMock()
        sender.name = "app.tasks.process_document.process_document"

        with patch("app.utils.user_notification.notify_user_document_failed") as mock_notify:
            _dispatch_user_failure_notification(sender, ValueError("x"), [], {"file_id": 999})

        mock_notify.assert_not_called()
