"""Tests for destination health: pausing full, unauthorized or unreachable destinations (#1346)."""

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest
import requests

from app.models import FileProcessingStep, FileRecord, IntegrationDirection, IntegrationType, UserIntegration
from app.utils import destination_health as dh

OWNER = "owner@example.test"


def _http_error(status: int) -> requests.exceptions.HTTPError:
    response = Mock(status_code=status)
    return requests.exceptions.HTTPError(f"{status} error", response=response)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_http_error(507), dh.REASON_QUOTA),
        (RuntimeError("Dropbox ApiError: path/insufficient_space"), dh.REASON_QUOTA),
        (RuntimeError("storageQuotaExceeded"), dh.REASON_QUOTA),
        (_http_error(401), dh.REASON_AUTH),
        (RuntimeError("invalid_grant: Token has been expired or revoked."), dh.REASON_AUTH),
        (RuntimeError("An error occurred (InvalidAccessKeyId)"), dh.REASON_AUTH),
        (requests.exceptions.ConnectionError("boom"), dh.REASON_UNREACHABLE),
        (requests.exceptions.ReadTimeout("slow"), dh.REASON_UNREACHABLE),
        (_http_error(503), dh.REASON_UNREACHABLE),
        (ValueError("Filename contains invalid characters"), None),
        (RuntimeError("invoice_401.pdf rejected: unsupported type"), None),
        (_http_error(400), None),
    ],
)
def test_classify_destination_error(exc, expected):
    assert dh.classify_destination_error(exc) == expected


def _integration(db, name="Paperless") -> UserIntegration:
    integration = UserIntegration(
        owner_id=OWNER,
        direction=IntegrationDirection.DESTINATION,
        integration_type=IntegrationType.S3,
        name=name,
        config="{}",
        credentials=None,
        is_active=True,
    )
    db.add(integration)
    db.commit()
    db.refresh(integration)
    return integration


def _file(db, tmp_path, name="a") -> FileRecord:
    path = tmp_path / f"{name}.pdf"
    path.write_bytes(b"%PDF-1.4")
    record = FileRecord(
        owner_id=OWNER,
        filehash=f"h-{name}",
        original_filename=f"{name}.pdf",
        local_filename=str(path),
        processed_file_path=str(path),
        file_size=8,
        mime_type="application/pdf",
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


@pytest.mark.unit
@pytest.mark.requires_db
def test_pause_and_resume_happen_once(db_session):
    integration = _integration(db_session)
    assert dh.pause_destination(db_session, integration.id, dh.REASON_QUOTA, "full") is True
    assert dh.pause_destination(db_session, integration.id, dh.REASON_QUOTA, "full") is False
    db_session.refresh(integration)
    assert integration.paused_reason == dh.REASON_QUOTA
    assert dh.resume_destination(db_session, integration.id) is True
    assert dh.resume_destination(db_session, integration.id) is False
    db_session.refresh(integration)
    assert integration.paused_at is None


@pytest.mark.unit
@pytest.mark.requires_db
def test_deferred_deliveries_are_found_oldest_first(db_session, tmp_path):
    integration = _integration(db_session)
    a = _file(db_session, tmp_path, "a")
    b = _file(db_session, tmp_path, "b")
    dh.mark_delivery_deferred(db_session, a.id, integration.id, dh.REASON_AUTH)
    dh.mark_delivery_deferred(db_session, b.id, integration.id, dh.REASON_AUTH)
    # A normal pending step without the marker is not a deferred delivery.
    db_session.add(FileProcessingStep(file_id=b.id, step_name="upload_to_dropbox", status="pending"))
    db_session.commit()

    waiting = dh.deferred_deliveries(db_session, integration.id)
    assert [file_id for file_id, _ in waiting] == [a.id, b.id]
    assert dh.deferred_deliveries(db_session, integration.id, limit=1)[0][0] == a.id


@contextmanager
def _session_factory(db):
    class _Ctx:
        def __enter__(self):
            return db

        def __exit__(self, *args):
            return False

    with patch("app.tasks.upload_to_user_integration.SessionLocal", side_effect=_Ctx):
        yield


def _run(path, integration_id, file_id, probe=False):
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    upload_to_user_integration.request.id = "test-task"
    return upload_to_user_integration.__wrapped__(
        file_path=path, integration_id=integration_id, file_id=file_id, probe=probe
    )


@pytest.mark.unit
@pytest.mark.requires_db
def test_full_destination_pauses_once_and_defers_documents(db_session, tmp_path):
    from app.tasks import upload_to_user_integration as mod

    integration = _integration(db_session)
    files = [_file(db_session, tmp_path, f"f{i}") for i in range(3)]
    handler = Mock(side_effect=RuntimeError("Dropbox ApiError: insufficient_space"))

    with (
        _session_factory(db_session),
        patch.dict(mod._UPLOAD_HANDLERS, {IntegrationType.S3: handler}),
        patch.object(mod, "log_task_progress"),
        patch.object(mod.destination_health, "notify_paused") as notify,
    ):
        results = [_run(f.processed_file_path, integration.id, f.id) for f in files]

    assert [r["status"] for r in results] == ["Deferred"] * 3
    # Only the first document reached the destination; the others waited.
    assert handler.call_count == 1
    notify.assert_called_once()
    db_session.refresh(integration)
    assert integration.paused_reason == dh.REASON_QUOTA
    assert len(dh.deferred_deliveries(db_session, integration.id)) == 3


@pytest.mark.unit
@pytest.mark.requires_db
def test_successful_probe_resumes_and_queues_waiting(db_session, tmp_path):
    from app.tasks import upload_to_user_integration as mod

    integration = _integration(db_session)
    a = _file(db_session, tmp_path, "a")
    b = _file(db_session, tmp_path, "b")
    dh.pause_destination(db_session, integration.id, dh.REASON_UNREACHABLE, "down")
    dh.mark_delivery_deferred(db_session, a.id, integration.id, dh.REASON_UNREACHABLE)
    dh.mark_delivery_deferred(db_session, b.id, integration.id, dh.REASON_UNREACHABLE)

    def succeed(*args, **kwargs):
        # The real task marks the probed step as success through log_task_progress.
        step = db_session.query(FileProcessingStep).filter_by(file_id=a.id).one()
        step.status = "success"
        step.error_message = None
        db_session.commit()
        return {"status": "Completed"}

    with (
        _session_factory(db_session),
        patch.dict(mod._UPLOAD_HANDLERS, {IntegrationType.S3: Mock(side_effect=succeed)}),
        patch.object(mod, "log_task_progress"),
        patch.object(mod, "record_destination_link"),
        patch.object(mod.destination_health, "notify_resumed") as notify,
        patch.object(mod.upload_to_user_integration, "delay") as delay,
    ):
        result = _run(a.processed_file_path, integration.id, a.id, probe=True)

    assert result["status"] == "Completed"
    db_session.refresh(integration)
    assert integration.paused_at is None
    notify.assert_called_once()
    delay.assert_called_once_with(b.processed_file_path, integration.id, b.id)


@pytest.mark.unit
@pytest.mark.requires_db
def test_probe_task_sends_one_waiting_delivery_per_paused_destination(db_session, tmp_path):
    from app.tasks import upload_to_user_integration as mod

    paused_with_work = _integration(db_session, "A")
    paused_idle = _integration(db_session, "B")
    healthy = _integration(db_session, "C")
    a = _file(db_session, tmp_path, "a")
    b = _file(db_session, tmp_path, "b")
    for integ in (paused_with_work, paused_idle):
        dh.pause_destination(db_session, integ.id, dh.REASON_AUTH, "x")
    dh.mark_delivery_deferred(db_session, a.id, paused_with_work.id, dh.REASON_AUTH)
    dh.mark_delivery_deferred(db_session, b.id, paused_with_work.id, dh.REASON_AUTH)
    dh.mark_delivery_deferred(db_session, a.id, healthy.id, dh.REASON_AUTH)

    with _session_factory(db_session), patch.object(mod.upload_to_user_integration, "delay") as delay:
        result = mod.probe_paused_destinations()

    assert result == {"probed": 1, "resumed_without_waiting": 1}
    delay.assert_called_once_with(a.processed_file_path, paused_with_work.id, a.id, probe=True)
    db_session.refresh(paused_idle)
    assert paused_idle.paused_at is None


@pytest.mark.unit
def test_paused_state_is_serialised():
    from app.api.integrations import _to_response

    integ = Mock(spec=UserIntegration)
    integ.configure_mock(
        id=1,
        owner_id=OWNER,
        direction="DESTINATION",
        integration_type="S3",
        name="x",
        config=None,
        credentials=None,
        is_active=True,
        last_used_at=None,
        last_error=None,
        paused_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        paused_reason="quota",
        created_at=None,
        updated_at=None,
    )
    data = _to_response(integ)
    assert data["paused_reason"] == "quota"
    assert data["paused_at"].startswith("2026-12-14")
