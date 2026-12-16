"""A user can select the current or next extraction level. Automation never inherits a click."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from celery.exceptions import Retry
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.api.review_queue import enqueue_low_confidence_review
from app.config import settings
from app.models import DocumentReviewItem, FileProcessingStep, FileRecord, TribeSettings, UserIntegration, UserProfile
from app.tasks.batch_tasks import reprocess_failed_documents
from app.tasks.clean_scan_pages import clean_scan_pages
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt
from app.tasks.rotate_pdf_pages import rotate_pdf_pages
from app.utils.ai_consent import ai_owner_scope
from app.utils.ai_quality import current_level, default_level, levels, model_for, next_level, resolve_level
from app.utils.tribe_scope import ensure_document_scope
from app.utils.upload_concurrency import UploadDestinationCapacityError
from app.utils.upload_priority import inherit_upload_priority

pytestmark = pytest.mark.integration
KEYS = ["standard", "gruendlich", "maximal"]


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    monkeypatch.setattr(settings, "ai_quality_levels", json.dumps([{"key": k, "model": "private-" + k} for k in KEYS]))
    monkeypatch.setattr(settings, "ai_quality_default_level", "standard")


def _make_file(db: Session, folder: Path, level: str | None, owner: str = "alice") -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    path = folder / f"{owner}-{level}.pdf"
    path.write_bytes(b"%PDF-1.6")
    record = FileRecord(
        filehash=path.name,
        original_filename=path.name,
        local_filename=str(path),
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=8,
        ai_quality_level=level,
    )
    db.add(record)
    db.commit()
    return record


@pytest.fixture
def document(configured: None, db_session: Session, tmp_path: Path) -> FileRecord:
    return _make_file(db_session, tmp_path, "gruendlich")


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        '[{"key":"standard","model":"a"},{"key":"maximal","model":"b"}]',
        "invalid",
        "{}",
        "[]",
        '[{"key":"einfach","model":"hidden"}]',
        '[{"key":"standard","model":""}]',
        '[{"key":"maximal","model":"a"},{"key":"standard","model":"b"}]',
    ],
)
def test_single_level_is_safe_fallback(monkeypatch: pytest.MonkeyPatch, raw: str | None) -> None:
    monkeypatch.setattr(settings, "ai_quality_levels", raw)
    monkeypatch.setattr(settings, "ai_model", "existing")
    assert levels() == {"standard": "existing"}
    assert next_level("standard") is None
    monkeypatch.setattr(settings, "ai_model", None)
    assert model_for("standard") == settings.openai_model


def test_order_and_default(configured: None, monkeypatch: pytest.MonkeyPatch) -> None:
    assert list(levels()) == KEYS
    assert [next_level(k) for k in KEYS] == ["gruendlich", "maximal", None]
    assert next_level("unknown") is None
    file = SimpleNamespace(ai_quality_level="gruendlich")
    assert resolve_level(file, None) == "standard"
    assert resolve_level(file, "maximal") == "standard"
    assert resolve_level(file, "gruendlich") == "gruendlich"
    monkeypatch.setattr(settings, "ai_quality_default_level", "maximal")
    assert resolve_level(file, None) == "maximal"
    monkeypatch.setattr(settings, "ai_quality_levels", '[{"key":"gruendlich","model":"x"}]')
    assert default_level() == "gruendlich"


def test_low_confidence_needs_a_click(document: FileRecord, db_session: Session, client: TestClient) -> None:
    with patch("app.api.files.process_document.delay", return_value=Mock(id="one")) as publish:
        item = enqueue_low_confidence_review(db_session, document, {"confidence_score": 1}, 50)
        db_session.commit()
        assert item is not None and db_session.query(DocumentReviewItem).count() == 1
        publish.assert_not_called()
        url = f"/api/files/{document.id}"
        for path in (url, "/api/review-queue/"):
            response = client.get(path)
            assert response.status_code == 200 and "private-" not in response.text
            info = response.json() if path == url else response.json()["items"][0]
            assert (info["quality_level"], info["next_quality_level"]) == ("gruendlich", "maximal")
        for payload, expected in [
            (None, "gruendlich"),
            ({"quality_level": "gruendlich"}, "gruendlich"),
            ({"quality_level": "maximal"}, "maximal"),
        ]:
            result = client.post(url + "/reprocess", json=payload)
            assert result.status_code == 200 and "private-" not in result.text
            assert publish.call_args.kwargs["quality_level"] == expected
            db_session.refresh(document)
            assert document.ai_quality_level == expected
        assert client.get(url).json()["next_quality_level"] is None


@pytest.mark.parametrize("key", ["maximal", "unknown", "einfach", ""])
def test_cannot_jump_or_request_unknown(
    document: FileRecord, db_session: Session, client: TestClient, key: str
) -> None:
    document.ai_quality_level = None
    db_session.commit()
    with patch("app.api.files.process_document.delay") as publish:
        result = client.post(f"/api/files/{document.id}/reprocess", json={"quality_level": key})
        assert result.status_code == 400
        assert "private-" not in result.text
        publish.assert_not_called()
        assert current_level(document) == "standard"


def test_bulk_click_uses_each_current_level(
    document: FileRecord, db_session: Session, tmp_path: Path, client: TestClient
) -> None:
    first = _make_file(db_session, tmp_path, None)
    last = _make_file(db_session, tmp_path, "maximal")
    ids = [first.id, document.id, last.id, first.id]
    with patch("app.api.files.process_document.apply_async", return_value=Mock(id="queued")) as publish:
        for step, expected in [(False, KEYS), (True, ["gruendlich", "maximal", "maximal"])]:
            response = client.post("/api/files/bulk-reprocess", json={"file_ids": ids, "step_up": step})
            assert response.status_code == 200 and "private-" not in response.text
            assert response.json()["at_top"] == ([last.id] if step else [])
            assert publish.call_count == 3
            delivered = {}
            for call in publish.call_args_list:
                assert call.kwargs["priority"] == 9
                assert call.kwargs["headers"]["work_list_owner"]
                args = call.kwargs["kwargs"]
                delivered[args["file_id"]] = args["quality_level"]
            assert delivered == dict(zip(ids[:3], expected, strict=True))
            publish.reset_mock()


def test_legacy_arrays_stay_low_priority(document: FileRecord, client: TestClient) -> None:
    def publish(*args, **kwargs):
        headers, properties = {}, {}
        inherit_upload_priority(headers, properties, None)
        assert headers["bulk_upload"] and properties["priority"] == 9
        assert kwargs["quality_level"] == "gruendlich"
        return Mock(id="queued")

    with patch("app.api.files.process_document.delay", side_effect=publish):
        response = client.post("/api/files/bulk-reprocess", json=[document.id])
        assert response.json()["task_ids"] == ["queued"]
    properties = {}
    inherit_upload_priority({}, properties, None)
    assert "priority" not in properties


@pytest.mark.parametrize("block", ["account", "source", "deleted_source", "tribe", "foreign"])
def test_consent_before_publication(
    document: FileRecord, db_session: Session, client: TestClient, tmp_path: Path, block: str
) -> None:
    if block == "account":
        db_session.add(UserProfile(user_id="alice", ai_processing_enabled=False))
    elif block == "source":
        source = UserIntegration(
            owner_id="alice",
            name="private",
            direction="SOURCE",
            integration_type="IMAP",
            config=json.dumps({"ai_processing": False}),
        )
        db_session.add(source)
        db_session.flush()
        document.source_integration_id = source.id
    elif block == "deleted_source":
        document.ai_source_locked = True
    elif block == "tribe":
        db_session.add(TribeSettings(tribe_id=document.tribe_id, ai_default_enabled=False))
    else:
        document = _make_file(db_session, tmp_path, None, "bob")
    db_session.commit()
    other = _make_file(db_session, tmp_path, "standard")
    with patch("app.api.files.process_document") as task:
        status = 404 if block == "foreign" else 409
        assert client.post(f"/api/files/{document.id}/reprocess").status_code == status
        assert (
            client.post(
                "/api/files/bulk-reprocess", json={"file_ids": [other.id, document.id], "step_up": True}
            ).status_code
            == status
        )
        assert not task.mock_calls


@pytest.mark.parametrize(
    ("explicit", "retries", "own", "redelivered", "expected"),
    [
        (None, 0, False, False, "standard"),
        ("gruendlich", 0, False, False, "gruendlich"),
        ("gruendlich", 1, False, False, "standard"),
        ("gruendlich", 0, False, True, "standard"),
        ("maximal", 0, False, False, "standard"),
        ("gruendlich", 0, True, False, "gruendlich"),
    ],
)
def test_provider_only_uses_verified_click(
    document: FileRecord,
    db_session: Session,
    explicit: str | None,
    retries: int,
    own: bool,
    redelivered: bool,
    expected: str,
) -> None:
    factory = sessionmaker(bind=db_session.get_bind())
    provider = Mock()
    provider._forced_model = "account-choice" if own else None
    provider.chat_completion.return_value = '{"document_type":"Invoice","quality_level":"maximal"}'
    module = "app.tasks.extract_metadata_with_gpt."
    extract_metadata_with_gpt.push_request(
        retries=retries, delivery_info={"redelivered": redelivered}, id="quality-test"
    )
    try:
        with (
            patch(module + "SessionLocal", factory),
            patch("app.database.SessionLocal", factory),
            ai_owner_scope("alice"),
            patch(module + "is_ai_provider_configured", return_value=not own),
            patch(module + "effective_ai_config", return_value={"model": "account-choice"} if own else None) as key,
            patch(module + "build_user_provider", return_value=provider) as user_provider,
            patch(module + "get_ai_provider", return_value=provider),
            patch(module + "log_task_progress"),
            patch(module + "embed_metadata_into_pdf.delay") as embed,
        ):
            result = extract_metadata_with_gpt.__wrapped__(
                "test.pdf", "Test invoice", document.id, quality_level=explicit
            )
            assert key.call_args.kwargs["tribe_id"] == document.tribe_id
            assert user_provider.called is own
            assert result["metadata"]["quality_level"] == expected
            assert provider.chat_completion.call_args.kwargs["model"] == (
                "account-choice" if own else "private-" + expected
            )
            assert embed.call_args.args[2]["quality_level"] == expected
            assert "private-" not in json.dumps(result)
            db_session.refresh(document)
            assert document.ai_quality_level == expected
    finally:
        extract_metadata_with_gpt.pop_request()


def test_scheduled_reprocessing_never_reuses_level(document: FileRecord, db_session: Session) -> None:
    db_session.add(FileProcessingStep(file_id=document.id, step_name="extract_metadata_with_gpt", status="failure"))
    db_session.commit()
    with (
        patch("app.tasks.batch_tasks.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.tasks.batch_tasks._update_job_status"),
        patch("app.tasks.process_document.process_document.delay") as publish,
    ):
        assert reprocess_failed_documents()["queued"] == 1
        assert "quality_level" not in publish.call_args.kwargs


def test_failed_dispatch_restores_previous_level(document: FileRecord, db_session: Session, client: TestClient) -> None:
    with patch("app.api.files.process_document.delay", side_effect=RuntimeError("private-maximal")):
        result = client.post(f"/api/files/{document.id}/reprocess", json={"quality_level": "maximal"})
        assert result.status_code == 500 and "private-" not in result.text
    db_session.refresh(document)
    assert document.ai_quality_level == "gruendlich"


def test_own_key_hides_upgrade(document: FileRecord, client: TestClient) -> None:
    with patch(
        "app.utils.ai_quality.effective_ai_config", return_value={"model": "private-own", "api_key": "test-key"}
    ):
        response = client.get(f"/api/files/{document.id}")
        assert response.json()["next_quality_level"] is None
        assert "uses_own_key" not in response.json()
        assert "test-key" not in response.text and "private-" not in response.text


@pytest.mark.parametrize(("retries", "redelivered"), [(0, False), (1, False), (0, True)])
def test_rotation_handoff_strips_retries(retries: int, redelivered: bool) -> None:
    rotate_pdf_pages.push_request(retries=retries, delivery_info={"redelivered": redelivered}, id="rotation")
    try:
        with (
            patch("app.tasks.rotate_pdf_pages.log_task_progress"),
            patch("app.tasks.rotate_pdf_pages.extract_metadata_with_gpt.delay") as publish,
        ):
            rotate_pdf_pages.__wrapped__("x.pdf", "text", {}, 5, quality_level="gruendlich")
            assert publish.call_args.kwargs == ({} if retries or redelivered else {"quality_level": "gruendlich"})
    finally:
        rotate_pdf_pages.pop_request()


def test_scan_step_respects_bulk_capacity() -> None:
    clean_scan_pages.push_request(headers={"work_list_owner": "account"})
    try:
        with (
            patch("app.utils.upload_concurrency.acquire", side_effect=UploadDestinationCapacityError()) as acquire,
            patch.object(clean_scan_pages, "retry", side_effect=Retry()),
            patch.object(clean_scan_pages, "_run_guarded") as run,
            pytest.raises(Retry),
        ):
            clean_scan_pages("document.pdf", 5, quality_level="gruendlich")
        acquire.assert_called_once_with("work-list:account", limit=2)
        run.assert_not_called()
        assert not clean_scan_pages.autoretry_for
    finally:
        clean_scan_pages.pop_request()


def test_provider_wait_discards_even_with_unchanged_counter() -> None:
    from app.utils.provider_limits import ProviderQuotaExceeded

    task = extract_metadata_with_gpt
    delivery = {"file_id": 12, "quality_level": "gruendlich"}
    task.push_request(called_directly=False, is_eager=True, retries=0, kwargs=delivery)
    try:
        with patch.object(task, "signature_from_request") as signature, pytest.raises(Retry):
            task.retry(exc=ProviderQuotaExceeded("busy", retry_after=20))
        assert signature.call_args.args[2] == {"file_id": 12}
        assert signature.call_args.kwargs["retries"] == 0
        assert delivery["quality_level"] == "gruendlich"
    finally:
        task.pop_request()


def test_terminal_errors_do_not_publish_aliases(document: FileRecord, db_session: Session) -> None:
    from app.celery_app import _dispatch_user_failure_notification

    failure = RuntimeError("private-maximal upstream error")
    args = ("scan.pdf", "text", document.id)
    with (
        patch("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.utils.user_notification.notify_user_document_failed") as notify,
        patch("app.tasks.retry_config.mark_bulk_terminal_failure") as mark,
    ):
        _dispatch_user_failure_notification(extract_metadata_with_gpt, failure, list(args), {})
        extract_metadata_with_gpt.on_failure(failure, "one", args, {}, None)
        assert "private-maximal" not in notify.call_args.kwargs["error"]
        assert "private-maximal" not in mark.call_args.args[1]


def test_instance_failure_message_omits_document_and_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.celery_app import task_failure_handler

    monkeypatch.setattr(settings, "notify_on_task_failure", True)
    with (
        patch("app.utils.notification.notify_celery_failure") as send,
        patch("app.celery_app._dispatch_user_failure_notification"),
    ):
        task_failure_handler(
            sender=extract_metadata_with_gpt,
            exception=RuntimeError("private-maximal"),
            args=["scan.pdf", "synthetic input", 1],
            kwargs={"cleaned_text": "synthetic input"},
        )
    send.assert_called_once()
    assert "private-maximal" not in str(send.call_args)
    assert "synthetic input" not in str(send.call_args)


def test_settings_display_never_exposes_models(configured: None) -> None:
    from app.utils.config_validator.settings_display import get_settings_for_display

    assert "private-maximal" not in str(get_settings_for_display(show_values=True))


@pytest.mark.parametrize("reason", ["access", "newer_click", "while_running"])
def test_worker_rechecks_scope_and_selection(document: FileRecord, db_session: Session, reason: str):
    factory = sessionmaker(bind=db_session.get_bind())
    if reason == "newer_click":
        document.ai_quality_level = "maximal"
        db_session.commit()
    module = "app.tasks.extract_metadata_with_gpt."
    provider = Mock()

    def next_click(*args, **kwargs):
        document.ai_quality_level = "maximal"
        db_session.commit()
        return '{"document_type":"Invoice"}'

    provider.chat_completion.side_effect = next_click
    with (
        patch(module + "SessionLocal", factory),
        patch("app.database.SessionLocal", factory),
        ai_owner_scope("other" if reason == "access" else "alice"),
        patch(module + "is_ai_provider_configured", return_value=True),
        patch(module + "get_ai_provider", return_value=provider),
        patch(module + "log_task_progress"),
        patch(module + "embed_metadata_into_pdf.delay") as embed,
    ):
        result = extract_metadata_with_gpt.__wrapped__(
            "test.pdf", "Test document", document.id, quality_level="gruendlich"
        )
    assert result["skipped"] is True
    assert provider.chat_completion.call_count == int(reason == "while_running")
    embed.assert_not_called()
    db_session.refresh(document)
    assert document.ai_quality_level == ("gruendlich" if reason == "access" else "maximal")
