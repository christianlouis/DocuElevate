"""Tests for resumable Dropbox corpus import and revision deduplication."""

import json
import os
from contextlib import nullcontext
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.models import CorpusLlmDailyUsage, DropboxImportJob, IntegrationDirection, IntegrationType, UserIntegration
from app.utils.encryption import encrypt_value


@pytest.fixture(autouse=True)
def _owned_import_coordinator_lock():
    client = MagicMock()
    with (
        patch(
            "app.tasks.dropbox_corpus_import._acquire_import_coordinator_lock",
            return_value=(client, "corpus-lock", "owner-token"),
        ),
        patch("app.tasks.dropbox_corpus_import._release_import_coordinator_lock"),
    ):
        yield


def _integration(db_session) -> UserIntegration:
    integration = UserIntegration(
        owner_id="owner@example.com",
        direction=IntegrationDirection.SOURCE,
        integration_type=IntegrationType.WATCH_FOLDER,
        name="Dropbox archive",
        config=json.dumps({"source_type": "dropbox", "folder_path": "/Documents"}),
        credentials=encrypt_value(
            json.dumps({"app_key": "app-key", "app_secret": "app-secret", "refresh_token": "refresh-token"})
        ),
        is_active=True,
    )
    db_session.add(integration)
    db_session.commit()
    db_session.refresh(integration)
    return integration


def test_dropbox_import_start_queues_owned_source(client, db_session):
    integration = _integration(db_session)
    with patch("app.tasks.dropbox_corpus_import.run_dropbox_corpus_import.apply_async") as apply_async:
        apply_async.return_value.id = "task-1"
        response = client.post("/api/dropbox-imports/", json={"integration_id": integration.id})

    assert response.status_code == 202
    assert response.json()["root_path"] == "/Documents"
    assert response.json()["mode"] == "backfill"
    assert response.json()["state"] == "queued"
    assert response.json()["task_id"] == "task-1"
    apply_async.assert_called_once_with(args=[response.json()["job_id"]], countdown=0, priority=9)


def test_watch_true_up_reuses_completed_cursor(db_session):
    integration = _integration(db_session)
    integration.config = json.dumps(
        {
            "source_type": "dropbox",
            "folder_path": "/Posteingang",
            "true_up_existing": True,
            "recursive": True,
        }
    )
    previous = DropboxImportJob(
        id="completed-job",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Posteingang",
        cursor="cursor-after-true-up",
        state="completed",
    )
    db_session.add(previous)
    db_session.commit()

    with patch("app.tasks.dropbox_corpus_import.run_dropbox_corpus_import.apply_async") as apply_async:
        from app.tasks.dropbox_corpus_import import queue_dropbox_watch_sync

        result = queue_dropbox_watch_sync(integration.id, db_session)

    queued = db_session.query(DropboxImportJob).filter(DropboxImportJob.id == result["job_id"]).one()
    assert result["mode"] == "incremental"
    assert queued.cursor == "cursor-after-true-up"
    assert queued.is_backfill is False
    apply_async.assert_called_once_with(args=[queued.id], countdown=0, priority=9)


def test_watch_true_up_marks_initial_job_as_backfill(db_session):
    integration = _integration(db_session)
    integration.config = json.dumps(
        {
            "source_type": "dropbox",
            "folder_path": "/Posteingang",
            "true_up_existing": True,
            "recursive": True,
        }
    )
    db_session.commit()

    with patch("app.tasks.dropbox_corpus_import.run_dropbox_corpus_import.apply_async"):
        from app.tasks.dropbox_corpus_import import queue_dropbox_watch_sync

        result = queue_dropbox_watch_sync(integration.id, db_session)

    queued = db_session.query(DropboxImportJob).filter(DropboxImportJob.id == result["job_id"]).one()
    assert result["mode"] == "true-up"
    assert queued.cursor is None
    assert queued.is_backfill is True


def test_watch_true_up_waits_for_folder_selection(db_session):
    integration = _integration(db_session)
    integration.config = json.dumps(
        {"source_type": "dropbox", "folder_path": "", "true_up_existing": True, "recursive": True}
    )
    db_session.commit()

    with patch("app.tasks.dropbox_corpus_import.run_dropbox_corpus_import.delay") as delay:
        from app.tasks.dropbox_corpus_import import queue_dropbox_watch_sync

        result = queue_dropbox_watch_sync(integration.id, db_session)

    assert result == {"status": "skipped", "detail": "Dropbox folder has not been selected"}
    delay.assert_not_called()


def test_watch_true_up_waits_for_oauth_grant(db_session):
    integration = _integration(db_session)
    integration.config = json.dumps(
        {"source_type": "dropbox", "folder_path": "/Posteingang", "true_up_existing": True, "recursive": True}
    )
    integration.credentials = None
    db_session.commit()

    with patch("app.tasks.dropbox_corpus_import.run_dropbox_corpus_import.delay") as delay:
        from app.tasks.dropbox_corpus_import import queue_dropbox_watch_sync

        result = queue_dropbox_watch_sync(integration.id, db_session)

    assert result == {"status": "skipped", "detail": "Dropbox authorization is incomplete"}
    delay.assert_not_called()


@pytest.mark.integration
def test_dropbox_import_rejects_invalid_integration_config(client, db_session):
    integration = _integration(db_session)
    integration.config = "not-json"
    db_session.commit()

    with patch("app.tasks.dropbox_corpus_import.run_dropbox_corpus_import.delay") as delay:
        response = client.post("/api/dropbox-imports/", json={"integration_id": integration.id})

    assert response.status_code == 409
    assert response.json()["detail"] == "Integration configuration is invalid"
    delay.assert_not_called()


def test_dropbox_file_revision_is_idempotent(db_session, tmp_path):
    integration = _integration(db_session)
    job = DropboxImportJob(
        id="job-1",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
    )
    db_session.add(job)
    db_session.commit()

    entry = SimpleNamespace(
        id="id:abc",
        rev="rev-1",
        name="invoice.pdf",
        size=8,
        path_lower="/documents/invoice.pdf",
        path_display="/Documents/invoice.pdf",
    )
    client = SimpleNamespace(files_download=lambda _path: (None, SimpleNamespace(content=b"%PDF-1")))

    with (
        patch("app.tasks.dropbox_corpus_import.settings.workdir", str(tmp_path)),
        patch("app.api.intake.process_document.delay") as delay,
    ):
        delay.return_value.id = "document-task-1"
        from app.tasks.dropbox_corpus_import import _import_file

        assert _import_file(db_session, job, integration, client, entry) == "queued"
        db_session.commit()
        assert _import_file(db_session, job, integration, client, entry) == "skipped"

        entry.rev = "rev-2"
        delay.return_value.id = "document-task-2"
        assert _import_file(db_session, job, integration, client, entry) == "queued"
        db_session.commit()

    assert delay.call_count == 2


@pytest.mark.unit
def test_dropbox_import_removes_download_when_queueing_fails(db_session, tmp_path):
    integration = _integration(db_session)
    job = DropboxImportJob(
        id="job-cleanup",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
    )
    db_session.add(job)
    db_session.commit()
    entry = SimpleNamespace(
        id="id:cleanup",
        rev="rev-1",
        name="invoice.pdf",
        size=8,
        path_lower="/documents/invoice.pdf",
        path_display="/Documents/invoice.pdf",
    )
    client = SimpleNamespace(files_download=lambda _path: (None, SimpleNamespace(content=b"%PDF-1")))

    with (
        patch("app.tasks.dropbox_corpus_import.settings.workdir", str(tmp_path)),
        patch("app.api.intake._queue_document", side_effect=RuntimeError("queue unavailable")),
    ):
        from app.tasks.dropbox_corpus_import import _import_file

        with pytest.raises(RuntimeError, match="queue unavailable"):
            _import_file(db_session, job, integration, client, entry)

    assert not list(tmp_path.glob("dropbox_*"))


@pytest.mark.unit
def test_dropbox_import_pauses_at_queue_high_watermark(db_session):
    integration = _integration(db_session)
    integration.config = json.dumps({"backfill_queue_high_watermark": 25, "backfill_resume_delay_seconds": 12})
    job = DropboxImportJob(
        id="job-backpressure",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
    )
    db_session.add(job)
    db_session.commit()

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=25),
        patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_import") as schedule,
    ):
        from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import

        result = run_dropbox_corpus_import.run(job.id)

    db_session.refresh(job)
    assert result == {
        "status": "paused",
        "job_id": job.id,
        "queue_depth": 25,
        "resume_in_seconds": 30,
    }
    assert job.state == "queued"
    assert "depth 25" in job.error
    schedule.assert_called_once_with(job.id, countdown=30)


def _queue_depth_redis(depths: dict[str, int], *, unacked: int = 0) -> MagicMock:
    """Return a Redis client whose pipeline answers with the given queue lengths."""
    client = MagicMock()
    client.__enter__.return_value = client
    pipe = client.pipeline.return_value
    pipe.__enter__.return_value = pipe
    pipe.execute.side_effect = lambda: [
        *(depths.get(call.args[0], 0) for call in pipe.llen.call_args_list),
        *([unacked] * pipe.hlen.call_count),
    ]
    return client


def _active_tasks(replies):
    inspect = patch("app.tasks.dropbox_corpus_import.celery.control.inspect")
    mock = inspect.start()
    mock.return_value.active.return_value = replies
    return inspect, mock


@pytest.mark.unit
def test_queue_depth_counts_priority_queues_and_worker_reserved_tasks():
    from app.celery_app import celery
    from app.tasks.dropbox_corpus_import import _pending_queue_depth

    steps = celery.conf.broker_transport_options["priority_steps"]
    redis_client = _queue_depth_redis({f"document_processor\x06\x16{steps[-1]}": 4}, unacked=6)
    inspect, _ = _active_tasks(None)
    try:
        with patch("app.tasks.dropbox_corpus_import.redis.Redis.from_url", return_value=redis_client):
            assert _pending_queue_depth() == 10
    finally:
        inspect.stop()

    pipe = redis_client.pipeline.return_value
    assert pipe.llen.call_count == 3 * len(steps)
    pipe.hlen.assert_called_once_with("unacked")
    pipe.execute.assert_called_once_with()
    redis_client.__exit__.assert_called_once()


@pytest.mark.unit
def test_queue_keys_follow_the_configured_priority_steps():
    from app.celery_app import celery
    from app.tasks.dropbox_corpus_import import _pipeline_queue_keys

    with patch.dict(celery.conf.broker_transport_options, {"priority_steps": [0, 5], "sep": ":"}):
        assert _pipeline_queue_keys() == [
            "document_processor",
            "document_processor:5",
            "default",
            "default:5",
            "celery",
            "celery:5",
        ]


@pytest.mark.unit
def test_queue_depth_excludes_late_acked_coordinator_delivery():
    from app.tasks.dropbox_corpus_import import _pending_queue_depth

    inspect, _ = _active_tasks({})
    try:
        with patch(
            "app.tasks.dropbox_corpus_import.redis.Redis.from_url", return_value=_queue_depth_redis({}, unacked=1)
        ):
            assert _pending_queue_depth(exclude_current_delivery=True) == 0
    finally:
        inspect.stop()


@pytest.mark.unit
def test_queue_depth_adds_running_tasks_redis_no_longer_knows():
    from app.tasks.dropbox_corpus_import import _pending_queue_depth

    replies = {
        "worker-1": [
            {"acknowledged": True, "delivery_info": {"routing_key": "document_processor"}},
            {"acknowledged": True, "delivery_info": {"routing_key": "imap"}},
            # Late acknowledgement: still in ``unacked`` and already counted there.
            {"acknowledged": False, "delivery_info": {"routing_key": "document_processor"}},
        ],
        "worker-2": None,
    }
    inspect, _ = _active_tasks(replies)
    try:
        with patch(
            "app.tasks.dropbox_corpus_import.redis.Redis.from_url", return_value=_queue_depth_redis({}, unacked=1)
        ):
            assert _pending_queue_depth() == 2
    finally:
        inspect.stop()


@pytest.mark.unit
def test_queue_depth_skips_worker_inspection_above_the_limit():
    from app.tasks.dropbox_corpus_import import _pending_queue_depth

    inspect, mock = _active_tasks({})
    try:
        with (
            patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_queue_high_watermark", 5),
            patch(
                "app.tasks.dropbox_corpus_import.redis.Redis.from_url",
                return_value=_queue_depth_redis({"default": 9}),
            ),
        ):
            assert _pending_queue_depth() == 9
    finally:
        inspect.stop()
    mock.assert_not_called()


@pytest.mark.unit
def test_queue_depth_keeps_the_redis_count_when_workers_do_not_answer():
    from app.tasks.dropbox_corpus_import import _pending_queue_depth

    inspect, mock = _active_tasks({})
    mock.side_effect = OSError("broker unavailable")
    try:
        with patch(
            "app.tasks.dropbox_corpus_import.redis.Redis.from_url", return_value=_queue_depth_redis({"celery": 3})
        ):
            assert _pending_queue_depth() == 3
    finally:
        inspect.stop()


@pytest.mark.unit
def test_queue_depth_is_unknown_when_redis_fails():
    from app.tasks.dropbox_corpus_import import _pending_queue_depth

    with patch("app.tasks.dropbox_corpus_import.redis.Redis.from_url", side_effect=OSError("down")):
        assert _pending_queue_depth() is None


@pytest.mark.unit
def test_corpus_token_budget_reserves_with_prompt_headroom(db_session):
    with (
        patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", 9_000_000),
        patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_llm_token_reservation_per_document", 1),
        patch("app.tasks.dropbox_corpus_import.settings.metadata_max_input_tokens", 8000),
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
    ):
        from app.tasks.dropbox_corpus_import import _reserve_corpus_llm_tokens

        usage_date, reservation = _reserve_corpus_llm_tokens()

    assert usage_date is not None
    assert reservation == 9500
    usage = db_session.query(CorpusLlmDailyUsage).filter_by(usage_date=usage_date).one()
    assert usage.reserved_tokens == 9500


@pytest.mark.unit
def test_corpus_token_budget_rejects_request_that_crosses_limit(db_session):
    frozen_now = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    db_session.add(CorpusLlmDailyUsage(usage_date=frozen_now.date(), reserved_tokens=8_995_000))
    db_session.commit()

    with (
        patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", 9_000_000),
        patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_llm_token_reservation_per_document", 10_000),
        patch("app.tasks.dropbox_corpus_import.settings.metadata_max_input_tokens", 8000),
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import.datetime") as clock,
    ):
        clock.now.return_value = frozen_now
        clock.combine.side_effect = datetime.combine
        clock.min = datetime.min
        from app.tasks.dropbox_corpus_import import CorpusDailyBudgetReached, _reserve_corpus_llm_tokens

        with pytest.raises(CorpusDailyBudgetReached) as error:
            _reserve_corpus_llm_tokens()

    assert error.value.used == 8_995_000
    assert error.value.budget == 9_000_000
    assert error.value.retry_after_seconds == 43_205
    usage = db_session.query(CorpusLlmDailyUsage).filter_by(usage_date=frozen_now.date()).one()
    assert usage.reserved_tokens == 8_995_000


@pytest.mark.unit
def test_corpus_token_budget_fails_closed_when_counter_is_unavailable():
    with (
        patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", 9_000_000),
        patch("app.tasks.dropbox_corpus_import.SessionLocal", side_effect=RuntimeError("database unavailable")),
    ):
        from app.tasks.dropbox_corpus_import import CorpusDailyBudgetUnavailable, _reserve_corpus_llm_tokens

        with pytest.raises(CorpusDailyBudgetUnavailable, match="Could not reserve"):
            _reserve_corpus_llm_tokens()


@pytest.mark.unit
def test_corpus_token_budget_mutations_refresh_usage_timestamp(db_session):
    # SQLite returns a naive value for DateTime(timezone=True), while
    # PostgreSQL preserves the offset. A naive sentinel remains portable.
    old_timestamp = datetime(2020, 1, 1)
    usage = CorpusLlmDailyUsage(
        usage_date=datetime.now(timezone.utc).date(),
        reserved_tokens=10_000,
        updated_at=old_timestamp,
    )
    db_session.add(usage)
    db_session.commit()

    with (
        patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", 9_000_000),
        patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_llm_token_reservation_per_document", 10_000),
        patch("app.tasks.dropbox_corpus_import.settings.metadata_max_input_tokens", 8000),
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
    ):
        from app.tasks.dropbox_corpus_import import _release_corpus_llm_tokens, _reserve_corpus_llm_tokens

        reservation = _reserve_corpus_llm_tokens()
        db_session.expire_all()
        refreshed = db_session.query(CorpusLlmDailyUsage).filter_by(usage_date=usage.usage_date).one()
        assert refreshed.reserved_tokens == 20_000
        assert refreshed.updated_at.replace(tzinfo=None) > old_timestamp

        refreshed.updated_at = old_timestamp
        db_session.commit()
        _release_corpus_llm_tokens(reservation)
        db_session.expire_all()
        refreshed = db_session.query(CorpusLlmDailyUsage).filter_by(usage_date=usage.usage_date).one()
        assert refreshed.reserved_tokens == 10_000
        assert refreshed.updated_at.replace(tzinfo=None) > old_timestamp


@pytest.mark.unit
def test_corpus_token_budget_rejects_negative_global_setting():
    with patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", -1):
        from app.tasks.dropbox_corpus_import import CorpusDailyBudgetUnavailable, _reserve_corpus_llm_tokens

        with pytest.raises(CorpusDailyBudgetUnavailable, match="Negative corpus backfill token budgets are invalid"):
            _reserve_corpus_llm_tokens()


@pytest.mark.unit
def test_incremental_watch_job_bypasses_backfill_token_budget():
    job = SimpleNamespace(is_backfill=False)
    integration = SimpleNamespace(config="{}")
    with patch(
        "app.tasks.dropbox_corpus_import._reserve_corpus_llm_tokens", return_value=(date(2026, 7, 15), 42)
    ) as reserve:
        from app.tasks.dropbox_corpus_import import _reserve_job_llm_tokens

        assert _reserve_job_llm_tokens(job, integration) == (None, 0)
    reserve.assert_not_called()


@pytest.mark.unit
def test_initial_backfill_job_uses_token_budget():
    job = SimpleNamespace(is_backfill=True)
    integration = SimpleNamespace(
        config=json.dumps({"backfill_token_budget_enabled": True, "backfill_daily_llm_token_budget": 8_500_000})
    )
    with (
        patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", 8_500_000),
        patch(
            "app.tasks.dropbox_corpus_import._reserve_corpus_llm_tokens", return_value=(date(2026, 7, 15), 9500)
        ) as reserve,
    ):
        from app.tasks.dropbox_corpus_import import _reserve_job_llm_tokens

        assert _reserve_job_llm_tokens(job, integration) == (date(2026, 7, 15), 9500)
    reserve.assert_called_once_with(budget=8_500_000)


@pytest.mark.unit
def test_initial_backfill_negative_budget_fails_closed():
    job = SimpleNamespace(is_backfill=True)
    integration = SimpleNamespace(config=json.dumps({"backfill_daily_llm_token_budget": 1}))
    with patch("app.tasks.dropbox_corpus_import._reserve_corpus_llm_tokens") as reserve:
        with patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", -1):
            from app.tasks.dropbox_corpus_import import CorpusDailyBudgetUnavailable, _reserve_job_llm_tokens

            with pytest.raises(
                CorpusDailyBudgetUnavailable, match="Negative corpus backfill token budgets are invalid"
            ):
                _reserve_job_llm_tokens(job, integration)
    reserve.assert_not_called()


@pytest.mark.unit
def test_initial_backfill_fractional_negative_budget_fails_closed():
    job = SimpleNamespace(is_backfill=True)
    integration = SimpleNamespace(config=json.dumps({"backfill_daily_llm_token_budget": 1}))
    with patch("app.tasks.dropbox_corpus_import._reserve_corpus_llm_tokens") as reserve:
        with patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", -0.5):
            from app.tasks.dropbox_corpus_import import CorpusDailyBudgetUnavailable, _reserve_job_llm_tokens

            with pytest.raises(
                CorpusDailyBudgetUnavailable, match="Negative corpus backfill token budgets are invalid"
            ):
                _reserve_job_llm_tokens(job, integration)
    reserve.assert_not_called()


@pytest.mark.unit
def test_initial_backfill_budget_ignores_tenant_override():
    job = SimpleNamespace(is_backfill=True)
    integration = SimpleNamespace(
        config=json.dumps({"backfill_token_budget_enabled": False, "backfill_daily_llm_token_budget": 0})
    )
    with patch(
        "app.tasks.dropbox_corpus_import._reserve_corpus_llm_tokens", return_value=(date(2026, 7, 15), 42)
    ) as reserve:
        with patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_daily_llm_token_budget", 100):
            from app.tasks.dropbox_corpus_import import _reserve_job_llm_tokens

            assert _reserve_job_llm_tokens(job, integration) == (date(2026, 7, 15), 42)
        reserve.assert_called_once_with(budget=100)


@pytest.mark.unit
@pytest.mark.parametrize("value", [True, "true", "1", "yes", "on"])
def test_initial_backfill_index_first_can_be_enabled_live(value):
    integration = SimpleNamespace(config=json.dumps({"backfill_index_first_enabled": value}))

    with patch("app.tasks.dropbox_corpus_import.settings.vector_index_enabled", True):
        from app.tasks.dropbox_corpus_import import _index_first_enabled

        assert _index_first_enabled(integration) is True


@pytest.mark.unit
@pytest.mark.parametrize(
    ("config", "index_only", "expected"),
    [
        ({"backfill_download_concurrency": 4}, True, 4),
        ({"backfill_download_concurrency": 99}, True, 8),
        ({"backfill_download_concurrency": "invalid"}, True, 1),
        ({"backfill_download_concurrency": 4}, False, 1),
    ],
)
def test_index_first_download_concurrency_is_live_bounded_and_scoped(config, index_only, expected):
    from app.tasks.dropbox_corpus_import import _index_first_download_concurrency

    with patch("app.tasks.dropbox_corpus_import.settings.corpus_backfill_download_concurrency", 1):
        assert _index_first_download_concurrency(config, index_only=index_only) == expected


@pytest.mark.unit
def test_index_first_backfill_bypasses_llm_budget_and_queues_direct_processing(db_session, tmp_path):
    integration = _integration(db_session)
    integration.config = json.dumps({"backfill_index_first_enabled": True})
    job = DropboxImportJob(
        id="job-index-first",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
        is_backfill=True,
    )
    db_session.add(job)
    db_session.commit()
    entry = SimpleNamespace(
        id="id:index-first",
        rev="rev-1",
        name="notes.docx",
        size=8,
        path_lower="/documents/notes.docx",
        path_display="/Documents/notes.docx",
    )
    client = SimpleNamespace(files_download=lambda _path: (None, SimpleNamespace(content=b"document")))

    with (
        patch("app.tasks.dropbox_corpus_import.settings.workdir", str(tmp_path)),
        patch("app.tasks.dropbox_corpus_import.settings.vector_index_enabled", True),
        patch("app.tasks.dropbox_corpus_import._reserve_job_llm_tokens") as reserve,
        patch("app.api.intake._queue_document") as queue_document,
        patch.object(db_session, "commit", wraps=db_session.commit) as commit,
    ):

        def assert_committed_before_queue(*_args, **kwargs):
            assert commit.call_count == 1
            return SimpleNamespace(id=kwargs["task_id"])

        queue_document.side_effect = assert_committed_before_queue
        from app.tasks.dropbox_corpus_import import _import_file

        assert _import_file(db_session, job, integration, client, entry) == "queued"

    reserve.assert_not_called()
    queue_document.assert_called_once()
    assert queue_document.call_args.kwargs["index_only"] is True
    assert queue_document.call_args.kwargs["task_id"]


@pytest.mark.unit
def test_index_first_import_consumes_prefetched_file_without_redownloading(db_session, tmp_path):
    integration = _integration(db_session)
    integration.config = json.dumps({"backfill_index_first_enabled": True})
    job = DropboxImportJob(
        id="job-index-first-prefetched",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
        is_backfill=True,
    )
    db_session.add(job)
    db_session.commit()
    entry = SimpleNamespace(
        id="id:prefetched",
        rev="rev-1",
        name="notes.pdf",
        size=8,
        path_lower="/documents/notes.pdf",
        path_display="/Documents/notes.pdf",
    )
    prefetched_path = tmp_path / "prefetched.pdf"
    prefetched_path.write_bytes(b"document")
    client = MagicMock()

    with (
        patch("app.tasks.dropbox_corpus_import.settings.workdir", str(tmp_path)),
        patch("app.tasks.dropbox_corpus_import.settings.vector_index_enabled", True),
        patch("app.api.intake._queue_document", return_value=SimpleNamespace(id="task-id")),
    ):
        from app.tasks.dropbox_corpus_import import _import_file

        assert (
            _import_file(
                db_session,
                job,
                integration,
                client,
                entry,
                prefetched_path=str(prefetched_path),
            )
            == "queued"
        )

    client.files_download.assert_not_called()
    assert not prefetched_path.exists()


@pytest.mark.unit
def test_prefetch_reuses_one_dropbox_client_per_worker_thread(tmp_path):
    entries = [
        SimpleNamespace(
            name=f"notes-{index}.pdf",
            path_lower=f"/documents/notes-{index}.pdf",
        )
        for index in range(2)
    ]
    client = MagicMock()
    client.files_download.return_value = (None, SimpleNamespace(content=b"document"))

    with (
        patch("app.tasks.dropbox_corpus_import.settings.workdir", str(tmp_path)),
        patch("app.tasks.dropbox_corpus_import._PREFETCH_THREAD_STATE", SimpleNamespace()),
        patch(
            "app.tasks.dropbox_corpus_import._dropbox_client_from_stored_credentials",
            return_value=client,
        ) as client_factory,
    ):
        from app.tasks.dropbox_corpus_import import _prefetch_dropbox_entry

        paths = [_prefetch_dropbox_entry(4, "encrypted", entry) for entry in entries]

    assert client_factory.call_count == 1
    assert client.files_download.call_count == 2
    for path in paths:
        os.remove(path)


@pytest.mark.unit
def test_index_first_page_prefetches_downloads_in_parallel(db_session, tmp_path):
    integration = _integration(db_session)
    integration.config = json.dumps(
        {
            "backfill_index_first_enabled": True,
            "backfill_download_concurrency": 2,
        }
    )
    job = DropboxImportJob(
        id="job-index-first-parallel",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
        is_backfill=True,
    )
    db_session.add(job)
    db_session.commit()
    entries = [
        SimpleNamespace(
            id=f"id:parallel-{index}",
            rev="rev-1",
            name=f"notes-{index}.pdf",
            size=8,
            path_lower=f"/documents/notes-{index}.pdf",
            path_display=f"/Documents/notes-{index}.pdf",
        )
        for index in range(2)
    ]
    page = SimpleNamespace(entries=entries, cursor="cursor-1", has_more=False)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = page

    def fake_prefetch(_integration_id, _stored_credentials, entry):
        path = tmp_path / f"{entry.id.replace(':', '-')}.pdf"
        path.write_bytes(b"document")
        return str(path)

    def fake_import(_db, _job, _integration, _client, _entry, *, prefetched_path=None):
        assert prefetched_path is not None
        assert os.path.exists(prefetched_path)
        os.remove(prefetched_path)
        return "queued"

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
        patch("app.tasks.dropbox_corpus_import.settings.vector_index_enabled", True),
        patch("dropbox.files.FileMetadata", SimpleNamespace),
        patch("app.tasks.dropbox_corpus_import._prefetch_dropbox_entry", side_effect=fake_prefetch) as prefetch,
        patch("app.tasks.dropbox_corpus_import._import_file", side_effect=fake_import) as import_file,
        patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_ocr_backlog"),
    ):
        from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import

        result = run_dropbox_corpus_import.run(job.id)

    assert result["status"] == "completed"
    assert result["queued"] == 2
    assert prefetch.call_count == 2
    assert import_file.call_count == 2


@pytest.mark.unit
def test_lock_loss_during_prefetch_does_not_commit_or_fail_revision(db_session, tmp_path):
    from threading import Event

    from app.tasks.dropbox_corpus_import import (
        CorpusCoordinatorLockLost,
        _run_dropbox_corpus_import,
    )

    integration = _integration(db_session)
    integration.config = json.dumps(
        {
            "backfill_index_first_enabled": True,
            "backfill_download_concurrency": 2,
        }
    )
    job = DropboxImportJob(
        id="job-lock-loss-prefetch",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
        is_backfill=True,
    )
    db_session.add(job)
    db_session.commit()
    entry = SimpleNamespace(
        id="id:lock-loss",
        rev="rev-1",
        name="notes.pdf",
        size=8,
        path_lower="/documents/notes.pdf",
        path_display="/Documents/notes.pdf",
    )
    page = SimpleNamespace(entries=[entry], cursor="cursor-1", has_more=False)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = page
    lock_lost = Event()

    def lose_lock_during_prefetch(*_args):
        path = tmp_path / "notes.pdf"
        path.write_bytes(b"document")
        lock_lost.set()
        return str(path)

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
        patch("app.tasks.dropbox_corpus_import.settings.vector_index_enabled", True),
        patch("dropbox.files.FileMetadata", SimpleNamespace),
        patch(
            "app.tasks.dropbox_corpus_import._prefetch_dropbox_entry",
            side_effect=lose_lock_during_prefetch,
        ),
        patch("app.tasks.dropbox_corpus_import._import_file") as import_file,
        pytest.raises(CorpusCoordinatorLockLost, match="coordinator lock was lost"),
    ):
        _run_dropbox_corpus_import(None, job.id, lock_lost_event=lock_lost)

    db_session.refresh(job)
    assert job.failed == 0
    assert job.page_entry_keys == "[]"
    import_file.assert_not_called()


@pytest.mark.unit
def test_lock_loss_after_queueing_commits_current_revision_then_aborts(db_session):
    from threading import Event

    from app.tasks.dropbox_corpus_import import (
        CorpusCoordinatorLockLost,
        _run_dropbox_corpus_import,
    )

    integration = _integration(db_session)
    integration.config = json.dumps({"backfill_index_first_enabled": False})
    job = DropboxImportJob(
        id="job-lock-loss-after-queue",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
        is_backfill=True,
    )
    db_session.add(job)
    db_session.commit()
    entry = SimpleNamespace(
        id="id:queued-before-loss",
        rev="rev-1",
        name="notes.pdf",
        size=8,
        path_lower="/documents/notes.pdf",
        path_display="/Documents/notes.pdf",
    )
    page = SimpleNamespace(entries=[entry], cursor="cursor-1", has_more=False)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = page
    lock_lost = Event()

    def queue_then_lose_lock(*_args, **_kwargs):
        lock_lost.set()
        return "queued"

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
        patch("dropbox.files.FileMetadata", SimpleNamespace),
        patch("app.tasks.dropbox_corpus_import._import_file", side_effect=queue_then_lose_lock),
        pytest.raises(CorpusCoordinatorLockLost, match="coordinator lock was lost"),
    ):
        _run_dropbox_corpus_import(None, job.id, lock_lost_event=lock_lost)

    db_session.refresh(job)
    assert job.downloaded == 1
    assert job.queued == 1
    assert job.failed == 0
    assert "queued-before-loss" in job.page_entry_keys


@pytest.mark.unit
def test_index_first_prefetch_keeps_a_bounded_lookahead_window(db_session, tmp_path):
    from concurrent.futures import ThreadPoolExecutor as RealThreadPoolExecutor

    integration = _integration(db_session)
    integration.config = json.dumps(
        {
            "backfill_index_first_enabled": True,
            "backfill_download_concurrency": 2,
        }
    )
    job = DropboxImportJob(
        id="job-index-first-bounded-prefetch",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
        is_backfill=True,
    )
    db_session.add(job)
    db_session.commit()
    entries = [
        SimpleNamespace(
            id=f"id:bounded-{index}",
            rev="rev-1",
            name=f"notes-{index}.pdf",
            size=8,
            path_lower=f"/documents/notes-{index}.pdf",
            path_display=f"/Documents/notes-{index}.pdf",
        )
        for index in range(10)
    ]
    page = SimpleNamespace(entries=entries, cursor="cursor-1", has_more=False)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = page
    executors = []

    class TrackingExecutor:
        def __init__(self, *, max_workers, thread_name_prefix):
            self.submit_count = 0
            self.executor = RealThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix=thread_name_prefix,
            )
            executors.append(self)

        def submit(self, *args, **kwargs):
            self.submit_count += 1
            return self.executor.submit(*args, **kwargs)

        def shutdown(self, *, wait, cancel_futures):
            return self.executor.shutdown(wait=wait, cancel_futures=cancel_futures)

    def fake_prefetch(_integration_id, _stored_credentials, entry):
        path = tmp_path / f"{entry.id.replace(':', '-')}.pdf"
        path.write_bytes(b"document")
        return str(path)

    first_import = True

    def fake_import(_db, _job, _integration, _client, _entry, *, prefetched_path=None):
        nonlocal first_import
        if first_import:
            # Two initial submissions plus one replacement after consuming the
            # first future prove that the other seven entries were not queued.
            assert executors[0].submit_count == 3
            first_import = False
        assert prefetched_path is not None
        os.remove(prefetched_path)
        return "queued"

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
        patch("app.tasks.dropbox_corpus_import.settings.vector_index_enabled", True),
        patch("dropbox.files.FileMetadata", SimpleNamespace),
        patch("app.tasks.dropbox_corpus_import.ThreadPoolExecutor", TrackingExecutor),
        patch("app.tasks.dropbox_corpus_import._prefetch_dropbox_entry", side_effect=fake_prefetch) as prefetch,
        patch("app.tasks.dropbox_corpus_import._import_file", side_effect=fake_import),
        patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_ocr_backlog"),
    ):
        from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import

        result = run_dropbox_corpus_import.run(job.id)

    assert result["status"] == "completed"
    assert result["queued"] == 10
    assert prefetch.call_count == 10


@pytest.mark.unit
def test_index_first_falls_back_to_full_pipeline_when_vector_index_is_disabled():
    integration = SimpleNamespace(config=json.dumps({"backfill_index_first_enabled": True}))

    with patch("app.tasks.dropbox_corpus_import.settings.vector_index_enabled", False):
        from app.tasks.dropbox_corpus_import import _index_first_enabled

        assert _index_first_enabled(integration) is False


@pytest.mark.unit
def test_dropbox_import_pauses_until_utc_reset_at_daily_token_budget(db_session):
    integration = _integration(db_session)
    job = DropboxImportJob(
        id="job-token-budget",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
    )
    db_session.add(job)
    db_session.commit()
    entry = SimpleNamespace(id="id:invoice", rev="rev-1", name="invoice.pdf")
    page = SimpleNamespace(entries=[entry], cursor="cursor-1", has_more=True)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = page

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
        patch("dropbox.files.FileMetadata", SimpleNamespace),
        patch("app.tasks.dropbox_corpus_import._import_file") as import_file,
        patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_import") as schedule,
    ):
        from app.tasks.dropbox_corpus_import import CorpusDailyBudgetReached, run_dropbox_corpus_import

        import_file.side_effect = CorpusDailyBudgetReached(used=8_990_000, budget=9_000_000, retry_after_seconds=3600)
        result = run_dropbox_corpus_import.run(job.id)

    db_session.refresh(job)
    assert result == {
        "status": "paused",
        "reason": "daily_llm_token_budget",
        "job_id": job.id,
        "tokens_reserved": 8_990_000,
        "token_budget": 9_000_000,
        "resume_in_seconds": 900,
        "budget_resets_in_seconds": 3600,
    }
    assert job.state == "queued"
    assert job.cursor is None
    assert json.loads(job.page_entry_keys) == []
    assert job.discovered == 0
    schedule.assert_called_once_with(job.id, countdown=900)


@pytest.mark.unit
def test_budget_rechecks_use_stable_entry_keys_when_page_changes(db_session):
    integration = _integration(db_session)
    job = DropboxImportJob(
        id="job-page-progress",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
    )
    db_session.add(job)
    db_session.commit()
    first = SimpleNamespace(id="id:first", rev="rev-1", name="first.pdf")
    second = SimpleNamespace(id="id:second", rev="rev-1", name="second.pdf")
    inserted = SimpleNamespace(id="id:inserted", rev="rev-1", name="inserted.pdf")
    first_page = SimpleNamespace(entries=[first, second], cursor="cursor-1", has_more=False)
    changed_page = SimpleNamespace(entries=[inserted, first, second], cursor="cursor-2", has_more=False)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.side_effect = [first_page, changed_page, changed_page]

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
        patch("dropbox.files.FileMetadata", SimpleNamespace),
        patch("app.tasks.dropbox_corpus_import._import_file") as import_file,
        patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_import") as schedule,
    ):
        from app.tasks.dropbox_corpus_import import CorpusDailyBudgetReached, run_dropbox_corpus_import

        budget_reached = CorpusDailyBudgetReached(
            used=9_000_000,
            budget=9_000_000,
            retry_after_seconds=3600,
        )
        import_file.side_effect = ["queued", budget_reached]
        first_pause = run_dropbox_corpus_import.run(job.id)

        db_session.refresh(job)
        assert first_pause["reason"] == "daily_llm_token_budget"
        assert set(json.loads(job.page_entry_keys)) == {"id:first:rev-1"}
        assert job.discovered == 1
        assert job.queued == 1
        assert job.skipped == 0

        import_file.side_effect = ["queued", budget_reached]
        second_pause = run_dropbox_corpus_import.run(job.id)

        db_session.refresh(job)
        assert second_pause["reason"] == "daily_llm_token_budget"
        assert set(json.loads(job.page_entry_keys)) == {"id:first:rev-1", "id:inserted:rev-1"}
        assert job.discovered == 2
        assert job.queued == 2
        assert job.skipped == 0

        import_file.side_effect = ["queued"]
        completed = run_dropbox_corpus_import.run(job.id)

    db_session.refresh(job)
    assert completed["status"] == "completed"
    assert job.cursor == "cursor-2"
    assert json.loads(job.page_entry_keys) == []
    assert job.discovered == 3
    assert job.queued == 3
    assert job.skipped == 0
    assert import_file.call_args.args[-1] is second
    assert schedule.call_count == 2


@pytest.mark.unit
def test_invalid_page_progress_fails_closed_and_persists_error(db_session):
    integration = _integration(db_session)
    job = DropboxImportJob(
        id="job-invalid-page-progress",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
    )
    db_session.add(job)
    db_session.commit()

    job.page_entry_keys = "not-json"
    db_session.commit()
    page = SimpleNamespace(entries=[], cursor="cursor-1", has_more=True)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = page

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
    ):
        from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import

        with pytest.raises(RuntimeError, match="not valid JSON"):
            run_dropbox_corpus_import.run(job.id)

    db_session.refresh(job)
    assert job.state == "failed"
    assert job.error == "Saved Dropbox page progress is not valid JSON"


@pytest.mark.unit
def test_dropbox_import_uses_configured_provider_batch_size(db_session):
    integration = _integration(db_session)
    integration.config = json.dumps({"backfill_batch_size": 7})
    job = DropboxImportJob(
        id="job-small-page",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
    )
    db_session.add(job)
    db_session.commit()
    page = SimpleNamespace(entries=[], cursor="cursor-1", has_more=False)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = page

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
    ):
        from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import

        result = run_dropbox_corpus_import.run(job.id)

    assert result["status"] == "completed"
    dropbox_client.files_list_folder.assert_called_once_with(
        "/Documents",
        recursive=True,
        include_deleted=False,
        limit=7,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, 10),
        ({"backfill_batch_size": "7"}, 7),
        ({"backfill_batch_size": "not-a-number"}, 10),
        ({"backfill_batch_size": 0}, 1),
        ({"backfill_batch_size": 5000}, 2000),
    ],
)
def test_bounded_config_int_uses_safe_fallbacks_and_limits(config, expected):
    from app.tasks.dropbox_corpus_import import _bounded_config_int

    assert (
        _bounded_config_int(
            config,
            "backfill_batch_size",
            10,
            minimum=1,
            maximum=2000,
        )
        == expected
    )


@pytest.mark.unit
@pytest.mark.parametrize("override", ["not-a-number", [], {}])
def test_dropbox_import_ignores_invalid_provider_batch_size(db_session, override):
    integration = _integration(db_session)
    integration.config = json.dumps({"backfill_batch_size": override})
    job = DropboxImportJob(
        id=f"job-invalid-page-{type(override).__name__}",
        integration_id=integration.id,
        owner_id=integration.owner_id,
        root_path="/Documents",
    )
    db_session.add(job)
    db_session.commit()
    page = SimpleNamespace(entries=[], cursor="cursor-1", has_more=False)
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = page

    with (
        patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
        patch("app.tasks.dropbox_corpus_import._dropbox_client", return_value=dropbox_client),
    ):
        from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import

        result = run_dropbox_corpus_import.run(job.id)

    assert result["status"] == "completed"
    dropbox_client.files_list_folder.assert_called_once_with(
        "/Documents",
        recursive=True,
        include_deleted=False,
        limit=10,
    )


# ---------------------------------------------------------------------------
# Folder and sign-in must be settled before an import starts (#1078, #1050)
# ---------------------------------------------------------------------------


def _true_up_source(db_session, folder: str = "/Posteingang", **config) -> UserIntegration:
    integration = _integration(db_session)
    integration.config = json.dumps(
        {"source_type": "dropbox", "folder_path": folder, "true_up_existing": True, "recursive": True, **config}
    )
    db_session.commit()
    return integration


def _job(db_session, integration, job_id: str = "job", **values) -> DropboxImportJob:
    job = DropboxImportJob(
        id=job_id,
        integration_id=integration.id,
        owner_id=integration.owner_id,
        **{"root_path": "/Posteingang", **values},
    )
    db_session.add(job)
    db_session.commit()
    return job


def _run_import(db_session, job, dropbox_client, *, retries: int = 0):
    from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import

    run_dropbox_corpus_import.push_request(retries=retries)
    try:
        with (
            patch("app.tasks.dropbox_corpus_import.SessionLocal", return_value=nullcontext(db_session)),
            patch("app.tasks.dropbox_corpus_import._pending_queue_depth", return_value=0),
            patch("dropbox.Dropbox", return_value=dropbox_client),
            patch("dropbox.files.FileMetadata", SimpleNamespace),
            patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_import"),
            patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_ocr_backlog"),
        ):
            return run_dropbox_corpus_import.run(job.id)
    finally:
        run_dropbox_corpus_import.pop_request()


@pytest.mark.parametrize("folder", ["", "   ", None])
def test_manual_import_without_a_folder_is_refused(client, db_session, folder):
    integration = _integration(db_session)
    integration.config = json.dumps({"source_type": "dropbox", "folder_path": folder})
    db_session.commit()

    response = client.post("/api/dropbox-imports/", json={"integration_id": integration.id})

    assert response.status_code == 409
    assert db_session.query(DropboxImportJob).count() == 0


def test_job_with_a_blank_folder_never_lists_the_whole_account(db_session):
    integration = _integration(db_session)
    job = _job(db_session, integration, root_path=" ")
    dropbox_client = MagicMock()

    result = _run_import(db_session, job, dropbox_client)

    assert result["status"] == "failed"
    db_session.refresh(job)
    assert (job.state, job.error) == ("failed", "Dropbox folder has not been selected")
    dropbox_client.files_list_folder.assert_not_called()


def test_the_whole_account_needs_the_explicit_root(db_session):
    job = _job(db_session, _integration(db_session), root_path="/")
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = SimpleNamespace(entries=[], cursor="c", has_more=False)

    assert _run_import(db_session, job, dropbox_client)["status"] == "completed"
    assert dropbox_client.files_list_folder.call_args.args == ("",)


def test_missing_sign_in_ends_the_job_and_logs_the_field_not_the_value(db_session, caplog):
    integration = _integration(db_session)
    integration.credentials = encrypt_value(json.dumps({"app_key": "k-value", "app_secret": "s-value"}))
    job = _job(db_session, integration)

    result = _run_import(db_session, job, MagicMock())

    assert result["detail"] == "Dropbox source credentials are incomplete"
    db_session.refresh(job)
    assert job.state == "failed"
    assert "credentials are incomplete: " in caplog.text
    assert "s-value" not in caplog.text


def _auth_error():
    from dropbox.exceptions import AuthError

    return AuthError("request", "invalid_grant")


def test_revoked_sign_in_ends_the_job_without_a_retry(db_session):
    job = _job(db_session, _integration(db_session))
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.side_effect = _auth_error()

    assert _run_import(db_session, job, dropbox_client)["status"] == "failed"
    db_session.refresh(job)
    assert job.state == "failed"
    assert "Connect Dropbox again" in job.error


def test_sign_in_revoked_during_a_page_does_not_fail_every_document(db_session):
    job = _job(db_session, _integration(db_session))
    entry = SimpleNamespace(id="id:1", rev="r", name="a.pdf", size=1, path_lower="/a.pdf", path_display="/a.pdf")
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = SimpleNamespace(entries=[entry], cursor="c", has_more=False)
    dropbox_client.files_download.side_effect = _auth_error()

    assert _run_import(db_session, job, dropbox_client)["status"] == "failed"
    db_session.refresh(job)
    assert (job.state, job.failed, job.discovered, job.page_entry_keys) == ("failed", 0, 0, "[]")


def test_missing_folder_ends_the_job_and_expired_cursor_starts_a_new_listing(db_session):
    from dropbox.exceptions import ApiError
    from dropbox.files import ListFolderContinueError, ListFolderError, LookupError

    integration = _integration(db_session)
    gone = _job(db_session, integration, "gone")
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.side_effect = ApiError(
        "request", ListFolderError.path(LookupError.not_found), None, None
    )
    assert _run_import(db_session, gone, dropbox_client)["status"] == "failed"

    expired = _job(db_session, integration, "expired", cursor="old", page_entry_keys='["id:1:r"]')
    dropbox_client.files_list_folder_continue.side_effect = ApiError(
        "request", ListFolderContinueError.reset, None, None
    )
    with pytest.raises(ApiError):
        _run_import(db_session, expired, dropbox_client)
    db_session.refresh(expired)
    assert (expired.state, expired.cursor, expired.page_entry_keys) == ("running", None, "[]")


def test_transient_errors_fail_the_job_only_after_the_last_attempt(db_session):
    from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import

    job = _job(db_session, _integration(db_session))
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.side_effect = ConnectionError("reset with token=abc")

    with pytest.raises(ConnectionError):
        _run_import(db_session, job, dropbox_client)
    db_session.refresh(job)
    assert job.state == "running"

    with pytest.raises(ConnectionError):
        _run_import(db_session, job, dropbox_client, retries=run_dropbox_corpus_import.max_retries)
    db_session.refresh(job)
    assert (job.state, job.error) == ("failed", "Import stopped after several attempts (ConnectionError)")


def test_failed_import_waits_then_resumes_from_its_checkpoint(db_session):
    from app.tasks.dropbox_corpus_import import queue_dropbox_watch_sync

    integration = _true_up_source(db_session)
    job = _job(db_session, integration, state="failed", cursor="page-3", error="Dropbox sign-in is no longer valid.")

    with patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_import") as schedule:
        waiting = queue_dropbox_watch_sync(integration.id, db_session)
        assert waiting == {"status": "failed", "job_id": job.id, "error": "Dropbox sign-in is no longer valid."}
        schedule.assert_not_called()

        resumed = queue_dropbox_watch_sync(integration.id, db_session, retry_failed=True)
        schedule.assert_called_once_with(job.id)

    db_session.refresh(job)
    assert resumed == {"status": "queued", "job_id": job.id, "mode": "resume"}
    assert (job.state, job.cursor, job.error) == ("queued", "page-3", None)
    assert db_session.query(DropboxImportJob).count() == 1


def test_failed_import_resumes_by_itself_after_the_waiting_time(db_session):
    from app.tasks.dropbox_corpus_import import queue_dropbox_watch_sync

    integration = _true_up_source(db_session)
    job = _job(db_session, integration, state="failed", page_entry_keys="broken")
    db_session.query(DropboxImportJob).update({DropboxImportJob.updated_at: datetime(2020, 1, 1)})
    db_session.commit()

    with patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_import"):
        assert queue_dropbox_watch_sync(integration.id, db_session)["mode"] == "resume"
    db_session.refresh(job)
    assert job.page_entry_keys == "[]"


def test_choosing_another_folder_replaces_the_running_sync(db_session):
    from app.tasks.dropbox_corpus_import import queue_dropbox_watch_sync

    integration = _true_up_source(db_session, "/Rechnungen")
    old = _job(db_session, integration, "old", root_path="/Typed", state="running")

    with patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_import") as schedule:
        result = queue_dropbox_watch_sync(integration.id, db_session, replaced_root="/Typed")

    db_session.refresh(old)
    assert old.state == "superseded"
    schedule.assert_called_once_with(result["job_id"])
    assert db_session.get(DropboxImportJob, result["job_id"]).root_path == "/Rechnungen"

    dropbox_client = MagicMock()
    assert _run_import(db_session, old, dropbox_client) == {"status": "superseded", "job_id": "old"}
    dropbox_client.files_list_folder.assert_not_called()


def test_superseded_import_stops_before_its_next_document(db_session):
    job = _job(db_session, _integration(db_session))
    entries = [
        SimpleNamespace(id=f"id:{n}", rev="r", name=f"{n}.pdf", size=1, path_lower="/x", path_display="/x")
        for n in range(3)
    ]
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = SimpleNamespace(entries=entries, cursor="c", has_more=True)

    def choose_other_folder(*_args, **_kwargs):
        db_session.query(DropboxImportJob).update({DropboxImportJob.state: "superseded"}, synchronize_session=False)
        return "queued"

    with patch("app.tasks.dropbox_corpus_import._import_file", side_effect=choose_other_folder) as import_file:
        assert _run_import(db_session, job, dropbox_client)["status"] == "superseded"

    assert import_file.call_count == 1
    db_session.refresh(job)
    assert (job.state, job.cursor) == ("superseded", None)


# ---------------------------------------------------------------------------
# Prefetching (#1087)
# ---------------------------------------------------------------------------


def _prefetch_entry(name: str = "Notes 1.PDF"):
    return SimpleNamespace(name=name, path_lower=f"/documents/{name.lower()}")


@pytest.mark.unit
def test_prefetch_writes_the_download_and_leaves_no_part_file(tmp_path):
    from app.tasks.dropbox_corpus_import import _prefetch_dropbox_entry

    client = MagicMock()
    client.files_download.return_value = (None, SimpleNamespace(content=b"document"))
    with (
        patch("app.tasks.dropbox_corpus_import.settings.workdir", str(tmp_path)),
        patch("app.tasks.dropbox_corpus_import._PREFETCH_THREAD_STATE", SimpleNamespace()),
        patch("app.tasks.dropbox_corpus_import._dropbox_client_from_stored_credentials", return_value=client),
    ):
        path = _prefetch_dropbox_entry(4, "encrypted", _prefetch_entry())

    client.files_download.assert_called_once_with("/documents/notes 1.pdf")
    assert [str(item) for item in tmp_path.iterdir()] == [path]
    assert path.endswith(".pdf")
    with open(path, "rb") as handle:
        assert handle.read() == b"document"


@pytest.mark.unit
def test_prefetch_rejects_content_larger_than_the_upload_limit(tmp_path):
    from app.tasks.dropbox_corpus_import import _prefetch_dropbox_entry

    client = MagicMock()
    client.files_download.return_value = (None, SimpleNamespace(content=b"123456"))
    with (
        patch("app.tasks.dropbox_corpus_import.settings.workdir", str(tmp_path)),
        patch("app.tasks.dropbox_corpus_import.settings.max_upload_size", 5),
        patch("app.tasks.dropbox_corpus_import._PREFETCH_THREAD_STATE", SimpleNamespace()),
        patch("app.tasks.dropbox_corpus_import._dropbox_client_from_stored_credentials", return_value=client),
        pytest.raises(ValueError, match="upload limit"),
    ):
        _prefetch_dropbox_entry(4, "encrypted", _prefetch_entry())

    assert not list(tmp_path.iterdir())


@pytest.mark.unit
def test_prefetch_removes_the_part_file_when_moving_it_fails(tmp_path):
    from app.tasks.dropbox_corpus_import import _prefetch_dropbox_entry

    client = MagicMock()
    client.files_download.return_value = (None, SimpleNamespace(content=b"document"))
    with (
        patch("app.tasks.dropbox_corpus_import.settings.workdir", str(tmp_path)),
        patch("app.tasks.dropbox_corpus_import._PREFETCH_THREAD_STATE", SimpleNamespace()),
        patch("app.tasks.dropbox_corpus_import._dropbox_client_from_stored_credentials", return_value=client),
        patch("app.tasks.dropbox_corpus_import.os.replace", side_effect=OSError("disk full")) as replace,
        pytest.raises(OSError, match="disk full"),
    ):
        _prefetch_dropbox_entry(4, "encrypted", _prefetch_entry())

    assert replace.call_args.args[0].endswith(".part")
    assert not list(tmp_path.iterdir())


@pytest.mark.unit
def test_early_exit_removes_prefetched_files_nobody_consumed(db_session, tmp_path):
    from app.tasks.dropbox_corpus_import import CorpusDailyBudgetReached

    integration = _integration(db_session)
    integration.config = json.dumps({"backfill_index_first_enabled": True, "backfill_download_concurrency": 3})
    job = _job(db_session, integration, is_backfill=True)
    entries = [
        SimpleNamespace(id=f"id:{n}", rev="r", name=f"{n}.pdf", size=1, path_lower=f"/{n}", path_display=f"/{n}")
        for n in range(5)
    ]
    dropbox_client = MagicMock()
    dropbox_client.files_list_folder.return_value = SimpleNamespace(entries=entries, cursor="c", has_more=False)
    prefetched = []

    def prefetch(_integration_id, _credentials, entry):
        if entry.id == "id:2":
            raise OSError("download interrupted")
        path = tmp_path / entry.name
        path.write_bytes(b"document")
        prefetched.append(path)
        return str(path)

    with (
        patch("app.tasks.dropbox_corpus_import.settings.vector_index_enabled", True),
        patch("app.tasks.dropbox_corpus_import._prefetch_dropbox_entry", side_effect=prefetch),
        patch(
            "app.tasks.dropbox_corpus_import._import_file",
            side_effect=CorpusDailyBudgetReached(used=1, budget=1, retry_after_seconds=60),
        ),
    ):
        assert _run_import(db_session, job, dropbox_client)["status"] == "paused"

    assert len(prefetched) >= 2
    assert not list(tmp_path.iterdir())
