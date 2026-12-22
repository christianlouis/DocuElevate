"""Backlog admission must leave provider retries and unrelated upload steps intact."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import FileProcessingStep, FileRecord, ProcessingLog, UserProfile
from app.tasks.upload_to_notion import upload_to_notion_global
from app.tasks.upload_to_user_integration import upload_to_user_integration
from app.utils.i18n import translate
from app.utils.upload_concurrency import UploadDestinationCapacityError

PERSONAL = "upload_to_user_integration_7"


@contextmanager
def admission_request(task, headers):
    task.push_request(
        id="delivery-id",
        headers=headers,
        retries=2,
        called_directly=False,
        is_eager=True,
        delivery_info={"exchange": "", "routing_key": "upload_delivery", "priority": 9},
    )
    try:
        yield
    finally:
        task.pop_request()


@pytest.mark.parametrize("waits,shortest,longest", [(0, 30, 36), (119, 240, 360)])
def test_wait_preserves_provider_budget_route_and_headers(waits: int, shortest: int, longest: int) -> None:
    headers = {"redelivery_owner": "alice", "trace": "sample"}
    if waits:
        headers["redelivery_capacity_waits"] = waits
    task = upload_to_user_integration
    with (
        admission_request(task, headers),
        patch("app.utils.upload_concurrency.acquire", side_effect=["owner-lease", UploadDestinationCapacityError()]),
        patch("app.utils.upload_concurrency.release") as release,
        pytest.raises(Retry) as retried,
    ):
        task("sample.pdf", 7, file_id=1)
    release.assert_called_once_with("owner-lease")
    signature = retried.value.sig
    assert signature.args == ("sample.pdf", 7)
    assert signature.kwargs == {"file_id": 1}
    options = signature.options
    assert shortest <= options["countdown"] <= longest
    assert options["retries"] == 2
    assert options["queue"] == "upload_delivery"
    assert options["priority"] == 9
    assert options["headers"] == {**headers, "redelivery_capacity_waits": waits + 1}
    assert headers.get("redelivery_capacity_waits", 0) == waits

    with admission_request(task, options["headers"]), pytest.raises(Retry) as provider:
        task.retry(args=signature.args, kwargs=signature.kwargs, exc=RuntimeError("provider unavailable"))
    assert provider.value.sig.options["retries"] == 3
    assert provider.value.sig.options["headers"] == options["headers"]


def test_waiting_deliveries_open_no_lock_connection_and_ask_less_often() -> None:
    """Hundreds of deliveries can wait for one destination. Each only asks Redis for a slot (#1787)."""
    task = upload_to_user_integration
    countdowns = []
    headers: dict = {}
    with (
        patch("app.utils.upload_concurrency.acquire", side_effect=UploadDestinationCapacityError()),
        patch("app.services.account_lifecycle_lock.account_lifecycle_lock") as lock,
        patch("app.database.SessionLocal") as session,
    ):
        for _ in range(200):
            with admission_request(task, headers), pytest.raises(Retry) as retried:
                task("sample.pdf", 7, file_id=1)
            headers = retried.value.sig.options["headers"]
            countdowns.append(retried.value.sig.options["countdown"])
            assert retried.value.sig.options["retries"] == 2
    lock.assert_not_called()
    session.assert_not_called()
    assert headers["upload_capacity_waits"] == 200
    assert 30 <= countdowns[0] <= 36
    assert all(240 <= countdown <= 360 for countdown in countdowns[4:])


@pytest.fixture
def waiting_step(db_session: Session, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    db_session.add(FileRecord(id=1, owner_id="alice", filehash="synthetic", file_size=12, local_filename="sample.pdf"))
    db_session.add(UserProfile(user_id="alice", preferred_language="de"))
    db_session.flush()
    step = FileProcessingStep(file_id=1, step_name=PERSONAL, status="pending", delivery_override="split")
    db_session.add_all([step, FileProcessingStep(file_id=1, step_name="upload_to_s3", status="pending")])
    db_session.commit()
    with (
        patch("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.utils.upload_concurrency.acquire", side_effect=UploadDestinationCapacityError()),
        patch("app.utils.start_page.invalidate_attention_counts") as invalidate,
    ):
        yield step, invalidate


@pytest.mark.parametrize("personal", [True, False])
def test_wait_limit_returns_only_queued_step_to_work_list(waiting_step, db_session: Session, personal: bool) -> None:
    step, invalidate = waiting_step
    task = upload_to_user_integration if personal else upload_to_notion_global
    owner = "alice" if personal else "single-user"
    if not personal:
        db_session.get(FileRecord, 1).owner_id = None
        step.step_name = "upload_to_notion"
        db_session.commit()
    with (
        admission_request(task, {"redelivery_owner": owner, "redelivery_capacity_waits": 120}),
        pytest.raises(UploadDestinationCapacityError),
    ):
        if personal:
            task("sample.pdf", 7, file_id=1)
        else:
            task("sample.pdf", 1)

    db_session.refresh(step)
    assert step.status == "failure" and step.completed_at is not None
    assert step.delivery_override == "split"
    assert step.error_message == translate("delivery.capacity_exhausted", locale="de" if personal else "en")
    assert step.error_message != "delivery.capacity_exhausted"
    assert db_session.query(FileProcessingStep).filter_by(step_name="upload_to_s3").one().status == "pending"
    log = db_session.query(ProcessingLog).filter_by(task_id="delivery-id").one()
    assert (log.file_id, log.step_name, log.status, log.message) == (1, step.step_name, "failure", step.error_message)
    invalidate.assert_called_once_with("alice" if personal else None)


@pytest.mark.parametrize("owner,status", [("bob", "pending"), ("alice", "success"), ("alice", "in_progress")])
def test_wait_limit_leaves_foreign_and_superseded_steps_intact(
    waiting_step, db_session: Session, owner: str, status: str
) -> None:
    step, invalidate = waiting_step
    step.status = status
    db_session.commit()
    with (
        admission_request(upload_to_user_integration, {"redelivery_owner": owner, "redelivery_capacity_waits": 120}),
        pytest.raises(UploadDestinationCapacityError),
    ):
        upload_to_user_integration("sample.pdf", 7, file_id=1)
    db_session.refresh(step)
    assert (step.status, step.completed_at, step.error_message) == (status, None, None)
    assert db_session.query(ProcessingLog).filter_by(task_id="delivery-id").count() == 0
    invalidate.assert_not_called()


def test_wait_limit_retries_transient_database_outage_without_losing_budget() -> None:
    headers = {"redelivery_owner": "alice", "redelivery_capacity_waits": 120}
    with (
        admission_request(upload_to_user_integration, headers),
        patch("app.utils.upload_concurrency.acquire", side_effect=UploadDestinationCapacityError()),
        patch("app.database.SessionLocal", side_effect=DatabaseTimeout("pool busy")),
        pytest.raises(Retry) as retried,
    ):
        upload_to_user_integration("sample.pdf", 7, file_id=1)
    assert retried.value.sig.options["retries"] == 2
    assert retried.value.sig.options["headers"] == headers
