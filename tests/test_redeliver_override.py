"""One-off destination choices using synthetic PDFs and mocked providers."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import FileProcessingStep, FileRecord, IntegrationType, TribeMembership, UserIntegration
from app.tasks.prepare_delivery_copy import prepare_delivery_copy
from app.tasks.upload_to_notion import upload_to_notion
from app.tasks.upload_to_user_integration import upload_to_user_integration
from app.utils.pdf_delivery import delivery_path
from app.utils.step_timeout import PREPARING_DELIVERY_COPY, mark_stalled_steps_as_failed
from app.utils.upload_priority import inherit_upload_priority

DESTINATION = "upload_to_user_integration_7"
URL = "/api/files/1/redeliver"
BODY = {"destination": DESTINATION, "mode": "shrink"}
UPLOAD = "app.tasks.upload_to_user_integration."
PREPARE = "app.tasks.prepare_delivery_copy."


@pytest.fixture
def delivery(db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"sample" * 1000)
    cfg = {
        "max_message_size_bytes": 4000,
        "host": "smtp.example.test",
        "use_tls": False,
        "sender": "from@example.test",
        "recipient": "to@example.test",
        "size_policy": "link",
        "public_url_base": "https://safe.test",
    }
    db_session.add_all(
        [
            FileRecord(
                id=1,
                owner_id="alice",
                filehash="sample",
                file_size=1,
                local_filename=str(path),
                processed_file_path=str(path),
                original_filename=path.name,
            ),
            UserIntegration(
                id=7,
                owner_id="alice",
                integration_type=IntegrationType.EMAIL,
                direction="DESTINATION",
                name="Test destination",
                is_active=True,
                config=json.dumps(cfg),
            ),
        ]
    )
    db_session.flush()
    step = FileProcessingStep(file_id=1, step_name=DESTINATION, status="failure", error_message="too large")
    db_session.add(step)
    db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind())
    with (
        patch(UPLOAD + "SessionLocal", factory),
        patch(PREPARE + "SessionLocal", factory),
        patch("app.utils.logging.SessionLocal", factory),
    ):
        yield path, step


def test_options_override_and_duplicate(client: TestClient, delivery, db_session: Session) -> None:
    path, step = delivery
    options = client.get("/api/files/1/delivery-options", params={"destination": DESTINATION}).json()
    assert options == {
        "modes": ["as_is", "shrink", "split", "link"],
        "file_size": path.stat().st_size,
        "limit_bytes": 4000,
    }
    bad = client.post(URL, json={**BODY, "mode": "ocr"})
    assert bad.status_code == 400
    assert bad.json()["detail"]["modes"] == options["modes"]

    def queue(*args, **kwargs):
        headers, properties = {}, {}
        inherit_upload_priority(headers, properties, None)
        assert headers["redelivery_owner"] == "alice"
        assert properties["priority"] == 9
        return Mock(id="delayed")

    with patch.object(upload_to_user_integration, "delay", side_effect=queue) as send:
        assert client.post(URL, json=BODY).status_code == 200
        assert client.post(URL, json=BODY).status_code == 409
        send.assert_called_once_with(str(path), 7, file_id=1)
    db_session.refresh(step)
    assert step.delivery_override == "shrink"
    assert step.status == "pending"


def test_read_only_file_cannot_retry(client: TestClient, delivery) -> None:
    with (
        patch("app.api.files.has_file_role", return_value=False),
        patch.object(upload_to_user_integration, "delay") as send,
    ):
        assert client.post(URL, json=BODY).status_code == 404
        assert client.post("/api/files/1/retry-subtask", params={"subtask_name": DESTINATION}).status_code == 404
        assert client.post("/api/files/bulk-redeliver", json={"file_ids": [1]}).json()["queued"] == []
        send.assert_not_called()


@pytest.mark.parametrize("provider", ["icloud", "notion", "sharepoint", "email", "google_drive"])
def test_global_options_match_dispatch(client: TestClient, delivery, db_session: Session, provider: str) -> None:
    path, step = delivery
    destination = f"upload_to_{provider}"
    step.step_name = destination
    db_session.commit()
    options = client.get("/api/files/1/delivery-options", params={"destination": destination})
    assert options.json()["modes"] == ["as_is"]
    task = "upload_to_notion_global" if provider == "notion" else destination
    with patch(f"app.tasks.{destination}.{task}.delay", return_value=Mock(id="queued")) as publish:
        assert client.post(URL, json={"destination": destination, "mode": "as_is"}).status_code == 200
        if provider in {"email", "google_drive"}:
            publish.assert_called_once_with(str(path), file_id=1)
        else:
            publish.assert_called_once_with(str(path), 1)


def test_retired_destination_does_not_advertise_retry(client: TestClient, delivery, db_session: Session) -> None:
    step = delivery[1]
    step.step_name = "upload_to_retired"
    db_session.commit()
    options = client.get("/api/files/1/delivery-options", params={"destination": step.step_name})
    assert options.status_code == 400
    assert options.json()["detail"]["modes"] == []
    assert client.post(URL, json={"destination": step.step_name, "mode": "as_is"}).status_code == 400
    db_session.refresh(step)
    assert step.status == "failure"


def test_global_notion_unavailable_in_multi_user_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.files import _global_upload_tasks

    monkeypatch.setattr(settings, "multi_user_enabled", True)
    assert "upload_to_notion" not in _global_upload_tasks()


def test_bulk_cannot_publish_after_another_request_claims_the_step(
    client: TestClient, delivery, db_session: Session
) -> None:
    """Simulate a competing claim after selection and before the role check completes."""
    step = delivery[1]

    def competing_request(*args, **kwargs):
        db_session.query(FileProcessingStep).filter_by(id=step.id).update(
            {"status": "pending", "delivery_override": "split"}, synchronize_session=False
        )
        return True

    with (
        patch("app.api.files.has_file_role", side_effect=competing_request),
        patch.object(upload_to_user_integration, "delay") as publish,
    ):
        response = client.post("/api/files/bulk-redeliver", json={"file_ids": [1]})
    assert response.json()["queued"] == []
    publish.assert_not_called()
    db_session.refresh(step)
    assert step.status == "pending" and step.delivery_override == "split"


def test_bulk_publish_failure_restores_retryable_state(client: TestClient, delivery, db_session: Session) -> None:
    step = delivery[1]
    with patch.object(upload_to_user_integration, "delay", side_effect=RuntimeError("private broker details")):
        response = client.post("/api/files/bulk-redeliver", json={"file_ids": [1]})
    assert response.json()["queued"] == [] and len(response.json()["errors"]) == 1
    assert "private broker details" not in response.text
    db_session.refresh(step)
    assert (step.status, step.error_message) == ("failure", "too large")


def test_rejected_publication_restores_failure(client: TestClient, delivery, db_session: Session) -> None:
    with patch.object(upload_to_user_integration, "delay", side_effect=RuntimeError):
        assert client.post(URL, json=BODY).status_code == 503
    step = delivery[1]
    db_session.refresh(step)
    assert (step.status, step.error_message, step.delivery_override) == ("failure", "too large", None)


def test_foreign_file(client: TestClient, delivery, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    with patch("app.utils.user_scope.get_current_owner_id", return_value="mallory"):
        assert client.post(URL, json=BODY).status_code == 404
        assert client.get("/api/files/1/delivery-options", params={"destination": DESTINATION}).status_code == 404


@pytest.mark.parametrize("fits", [True, False])
def test_email_handoff_and_reuse(delivery, db_session: Session, fits: bool) -> None:
    path, step = delivery
    step.delivery_override = "shrink"
    db_session.commit()
    smtp = MagicMock()
    smtp.__enter__.return_value = smtp
    smtp.esmtp_features = {}
    smtp.sendmail.return_value = {}
    with (
        patch("smtplib.SMTP", return_value=smtp),
        patch(UPLOAD + "find_blocked_integration_host", return_value=None),
        patch("app.utils.pdf_delivery.optimize_pdf_bytes", return_value=None) as lossless,
        patch.object(prepare_delivery_copy, "apply_async") as queue,
        patch(PREPARE + "shrink_pdf", return_value=b"small" if fits else None) as shrink,
        patch.object(upload_to_user_integration, "apply_async") as send,
        patch(UPLOAD + "record_destination_link"),
    ):
        upload_to_user_integration.push_request(id="test-upload", headers={})
        prepare_delivery_copy.push_request(id="test-preparation")
        try:
            assert upload_to_user_integration.run(str(path), 7, 1)["status"] == "Preparing"
            lossless.assert_called_once()
            shrink.assert_not_called()
            smtp.sendmail.assert_not_called()
            db_session.refresh(step)
            assert (step.status, step.error_message) == ("in_progress", PREPARING_DELIVERY_COPY)
            queue.assert_called_once()
            kwargs = queue.call_args.kwargs
            assert kwargs["args"] == (1, DESTINATION, "shrink")
            assert 0 < kwargs["kwargs"]["target_bytes"] < 4000
            status = prepare_delivery_copy.run(*kwargs["args"], **kwargs["kwargs"])["status"]
            shrink.assert_called_once()
            db_session.refresh(step)
            if not fits:
                assert status == "Failed"
                assert step.status == "failure" and "limit" in step.error_message
                send.assert_not_called()
                return
            assert status == "Queued"
            send.assert_called_once()
            assert prepare_delivery_copy.run(*kwargs["args"], **kwargs["kwargs"])["status"] == "Skipped"
            copy = delivery_path(1, DESTINATION)
            assert copy.read_bytes() == b"small"
            assert upload_to_user_integration.run(str(path), 7, 1)["delivery_mode"] == "shrink"
            assert not copy.exists()
            smtp.sendmail.assert_called_once()
            db_session.refresh(step)
            assert step.delivery_override is None
            assert path.read_bytes() == b"sample" * 1000
            queue.assert_called_once()
        finally:
            prepare_delivery_copy.pop_request()
            upload_to_user_integration.pop_request()


def test_interrupted_handoff_remains_recoverable(delivery, db_session: Session) -> None:
    step = delivery[1]
    step.status = "in_progress"
    step.error_message = PREPARING_DELIVERY_COPY
    step.started_at = datetime.now(timezone.utc)
    db_session.commit()
    with (
        patch(PREPARE + "shrink_pdf", return_value=b"small"),
        patch.object(upload_to_user_integration, "apply_async", side_effect=SystemExit) as publish,
    ):
        with pytest.raises(SystemExit):
            prepare_delivery_copy.run(1, DESTINATION, "shrink", target_bytes=100, size_error="too large")
        repeated = prepare_delivery_copy.run(1, DESTINATION, "shrink", target_bytes=100, size_error="too large")
    assert repeated["status"] == "Skipped"
    publish.assert_called_once()
    db_session.refresh(step)
    assert step.status == "in_progress" and step.error_message is None
    step.started_at = datetime.now(timezone.utc) - timedelta(minutes=11)
    db_session.commit()
    assert mark_stalled_steps_as_failed(db_session, timeout_seconds=600) == 1
    assert step.status == "failure"


@pytest.mark.parametrize("superseded", [True, False])
def test_changed_source_fails_only_the_current_attempt(delivery, db_session: Session, superseded: bool) -> None:
    path, step = delivery
    step.status = "in_progress"
    step.error_message = PREPARING_DELIVERY_COPY
    step.started_at = datetime.now(timezone.utc)
    db_session.commit()

    def switch_source(*args, **kwargs):
        db_session.get(FileRecord, 1).processed_file_path = str(path.with_name("replacement.pdf"))
        if superseded:
            step.status = "success"
            step.error_message = None
        db_session.commit()
        return b"small"

    with (
        patch(PREPARE + "shrink_pdf", side_effect=switch_source),
        patch.object(upload_to_user_integration, "apply_async") as publish,
    ):
        result = prepare_delivery_copy.run(1, DESTINATION, "shrink", target_bytes=100, size_error="too large")
    publish.assert_not_called()
    assert not delivery_path(1, DESTINATION).exists()
    db_session.refresh(step)
    assert result["status"] == ("Skipped" if superseded else "Failed")
    assert step.status == ("success" if superseded else "failure")


@pytest.mark.parametrize(("shrunk", "expected"), [(b"smaller", b"smaller"), (None, b"sample" * 1000)])
def test_split_fallback_keeps_delivery_going(delivery, db_session: Session, shrunk: bytes | None, expected) -> None:
    """A destination that splits gets the best copy instead of a size failure."""
    path, step = delivery
    step.status = "in_progress"
    step.error_message = PREPARING_DELIVERY_COPY
    step.started_at = datetime.now(timezone.utc)
    db_session.commit()
    with (
        patch(PREPARE + "shrink_pdf", return_value=shrunk) as shrink,
        patch.object(upload_to_user_integration, "apply_async") as publish,
    ):
        result = prepare_delivery_copy.run(
            1, DESTINATION, "shrink", target_bytes=100, size_error="too large", split_fallback=True
        )
    assert result["status"] == "Queued"
    assert shrink.call_args.kwargs["best_effort"] is True
    publish.assert_called_once()
    assert delivery_path(1, DESTINATION).read_bytes() == expected
    assert path.read_bytes() == b"sample" * 1000


@pytest.mark.parametrize(("policy", "fallback"), [("split", True), ("stop", False), ("link", False)])
def test_notion_shrink_request_says_whether_it_splits(tmp_path: Path, policy: str, fallback: bool) -> None:
    from app.utils.pdf_delivery import SmallerCopyNeeded

    path = tmp_path / "document.pdf"
    path.write_bytes(b"x" * 2000)
    notion = "app.tasks.upload_to_notion."
    with (
        patch(notion + "_resolve_data_source", return_value="11111111-2222-3333-4444-555555555555"),
        patch(notion + "_workspace_upload_limit", return_value=1000),
        patch("app.utils.pdf_delivery.optimize_pdf_bytes", return_value=None),
        pytest.raises(SmallerCopyNeeded) as raised,
    ):
        upload_to_notion(
            str(path),
            {"attach_pdf": True, "shrink_pdf": True, "size_policy": policy, "document_url_base": "https://safe.test"},
            {"api_token": "dummy"},
            "synthetic",
            file_id=1,
        )
    assert raised.value.target_bytes == 1000
    assert raised.value.split_fallback is fallback


def test_notion_split_one_page(tmp_path: Path) -> None:
    path = tmp_path / "document.pdf"
    path.write_bytes(b"x" * 2000)
    parts = [tmp_path / "a.pdf", tmp_path / "b.pdf"]
    for part in parts:
        part.write_bytes(b"x" * 1000)
    notion = "app.tasks.upload_to_notion."
    page_id = "11111111-2222-3333-4444-555555555555"
    schema = Mock(status_code=200)
    schema.json.return_value = {"properties": {"Name": {"type": "title"}}}
    response = Mock(status_code=200)
    response.json.return_value = {"id": page_id}
    with (
        patch(notion + "_workspace_upload_limit", return_value=1000),
        patch(notion + "_upload_pdf", side_effect=["first", "second"]) as upload,
        patch(notion + "_request", side_effect=[schema, response]) as request,
        patch("app.utils.file_splitting.split_pdf_by_size", return_value=[str(p) for p in parts]),
    ):
        result = upload_to_notion(
            str(path),
            {"attach_pdf": True, "data_source_id": page_id, "size_policy": "split"},
            {"api_token": "dummy"},
            "synthetic",
            file_id=1,
        )
    assert result["delivery_mode"] == "split"
    assert [c.kwargs["filename"] for c in upload.call_args_list] == ["document (1 of 2).pdf", "document (2 of 2).pdf"]
    blocks = request.call_args.kwargs["json"]["children"]
    assert [b["file"]["file_upload"]["id"] for b in blocks if b["type"] == "file"] == ["first", "second"]


@pytest.mark.parametrize("backlog", [False, True])
def test_redelivery_limits_only_backlog_uploads(backlog: bool) -> None:
    from celery.app.task import Context
    from celery.utils.threads import LocalStack

    from app.tasks.retry_config import BaseTaskWithRetry, UploadTaskWithRetry

    task = UploadTaskWithRetry()
    task.name = "test_upload"
    task.request_stack = None
    if backlog:
        task.request_stack = LocalStack()
        task.request_stack.push(Context(headers={"redelivery_owner": "alice"}))
    with (
        patch("app.utils.upload_concurrency.acquire", side_effect=lambda name, **kwargs: name) as acquire,
        patch("app.utils.upload_concurrency.release") as release,
        patch.object(BaseTaskWithRetry, "__call__", return_value="sent"),
    ):
        assert task() == "sent"
        assert acquire.call_count == release.call_count == (2 if backlog else 1)
        acquire.assert_any_call("task:test_upload")
        release.assert_any_call("task:test_upload")
        if backlog:
            acquire.assert_any_call("redelivery:alice", limit=2)
            release.assert_any_call("redelivery:alice")


def test_multi_user_delivery_never_guesses_another_accounts_filename(
    client: TestClient, delivery, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, step = delivery
    stored = path.parent / "processed" / path.name
    stored.parent.mkdir()
    stored.write_bytes(b"other account")
    db_session.add(
        FileRecord(
            id=2,
            owner_id="bob",
            filehash="other",
            file_size=13,
            local_filename=str(stored),
            original_filename=path.name,
            processed_file_path=str(stored),
        )
    )
    record = db_session.get(FileRecord, 1)
    record.processed_file_path = None
    record.tenant_id, record.tribe_id = "tenant", "user-tribe"
    db_session.add(TribeMembership(tenant_id="tenant", tribe_id="user-tribe", user_id="alice"))
    db_session.commit()
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    with (
        patch("app.auth.get_current_user", return_value={"sub": "alice"}),
        patch.object(upload_to_user_integration, "delay") as send,
    ):
        response = client.post(URL, json=BODY)
        assert response.status_code == 400
        assert str(stored) not in response.text
        assert client.post("/api/files/bulk-redeliver", json={"file_ids": [1]}).json()["queued"] == []
        send.assert_not_called()
    db_session.refresh(step)
    assert step.status == "failure"


def test_strict_routing_applies_to_redelivery(
    client: TestClient, delivery, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = delivery[1]
    step.step_name = "upload_to_dropbox"
    db_session.commit()
    monkeypatch.setattr(settings, "strict_user_destination_routing", True)
    with patch("app.tasks.upload_to_dropbox.upload_to_dropbox.delay") as send:
        options = client.get("/api/files/1/delivery-options", params={"destination": step.step_name})
        assert options.status_code == 400
        assert options.json()["detail"]["modes"] == []
        assert client.post(URL, json={"destination": step.step_name, "mode": "as_is"}).status_code == 400
        assert client.post("/api/files/bulk-redeliver", json={"file_ids": [1]}).json()["queued"] == []
        send.assert_not_called()


@pytest.mark.parametrize("global_target", [False, True])
def test_uncertain_notion_page_is_never_replayed(
    client: TestClient, delivery, db_session: Session, global_target: bool
) -> None:
    step = delivery[1]
    if global_target:
        step.step_name = "upload_to_notion"
    else:
        db_session.get(UserIntegration, 7).integration_type = IntegrationType.NOTION
    previous = "Notion page creation outcome is uncertain; inspect Notion before retrying"
    step.error_message = previous
    db_session.commit()
    with (
        patch.object(upload_to_user_integration, "delay") as personal,
        patch("app.tasks.upload_to_notion.upload_to_notion_global.delay") as default,
    ):
        assert client.post(URL, json={"destination": step.step_name, "mode": "as_is"}).status_code == 409
        assert client.post("/api/files/1/retry-subtask", params={"subtask_name": step.step_name}).status_code == 409
        bulk = client.post("/api/files/bulk-redeliver", json={"file_ids": [1]}).json()
        assert bulk["queued"] == [] and len(bulk["errors"]) == 1
        personal.assert_not_called()
        default.assert_not_called()
    db_session.refresh(step)
    assert (step.status, step.error_message) == ("failure", previous)


def test_multi_user_delivery_checks_the_stored_source_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.utils.pdf_delivery import stored_delivery_source

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    source = tmp_path / "processed" / "document.pdf"
    source.parent.mkdir()
    source.write_bytes(b"synthetic")
    assert stored_delivery_source(str(source)) == source
    outside = tmp_path / "different.pdf"
    outside.write_bytes(b"synthetic")
    with pytest.raises(ValueError):
        stored_delivery_source(str(outside))
    with pytest.raises(ValueError):
        stored_delivery_source(None)
