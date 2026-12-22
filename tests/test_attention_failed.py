"""The failed work list must match the signed-in user's processing failures."""

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from celery.exceptions import Retry
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import FileProcessingStep, FileRecord, ProcessingLog
from app.tasks.process_document import process_document
from app.tasks.upload_to_user_integration import upload_to_user_integration
from app.utils.attention import build_failed_list
from app.utils.pdf_security import XML_PDF_MESSAGE, ZIP_PDF_MESSAGE
from app.utils.tribe_scope import ensure_document_scope, ensure_tribe_membership
from app.utils.upload_concurrency import UploadDestinationCapacityError, WorkListCapacityError
from app.utils.upload_priority import inherit_upload_priority


def _failure(
    db: Session,
    name: str,
    error: str,
    *,
    owner: str = "alice",
    digest: str = "",
    size: int = 1024,
    step: str = "check_text",
) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=digest,
        original_filename=name,
        local_filename="test.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=size,
    )
    db.add(record)
    db.flush()
    db.add(FileProcessingStep(file_id=record.id, step_name=step, status="failure", error_message=error))
    db.commit()
    return record


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make Alice the authenticated user of a multi-user installation."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})


@pytest.mark.usefixtures("signed_in")
def test_group_causes_and_fold_copies(db_session: Session) -> None:
    """Do not combine different causes, hashes or sizes, or include deliveries or foreign files."""
    db = db_session
    older = _failure(db, "locked.pdf", "Password required", digest="same")
    newer = _failure(db, "renamed.pdf", "Password required", digest="same")
    _failure(db, "broken.pdf", "invalid_pdf_stream", digest="same")
    _failure(db, "pages.pdf", "pdf_parser_limit")
    _failure(db, "lost.pdf", "No such file")
    first = _failure(db, "letter.pdf", "Unknown")
    last = _failure(db, "LETTER.pdf", "Unknown")
    _failure(db, "letter.pdf", "Unknown", size=100)
    _failure(db, "sent.pdf", "Unknown", step="upload_to_dropbox")
    _failure(db, "foreign.pdf", "Unknown", owner="bob")
    result = build_failed_list(db, Request({"type": "http"}), "alice")
    assert result["total"] == result["shown"] == 8
    groups = result["groups"]
    assert [group["cause"] for group in groups] == ["password", "damaged", "too_complex", "missing_file", "other"]
    assert [group["can_retry"] for group in groups] == [False, False, True, False, True]
    assert [group["count"] for group in groups] == [2, 1, 1, 1, 3]
    assert groups[0]["file_ids"] == [newer.id, older.id]
    assert groups[0]["documents"][0]["id"] == newer.id
    assert groups[0]["documents"][0]["copies"] == [older.id]
    assert len(groups[-1]["documents"]) == 2
    assert groups[-1]["documents"][1]["id"] == last.id
    assert groups[-1]["documents"][1]["copies"] == [first.id]


@pytest.mark.usefixtures("signed_in")
def test_page_and_start_link(client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """The failed tile opens a list of owned documents with visible, escaped errors."""
    monkeypatch.setattr(settings, "allow_file_delete", True)
    _failure(db_session, "locked.pdf", "password required <script>bad()</script>", digest="hidden-hash")
    _failure(db_session, "archive.pdf", ZIP_PDF_MESSAGE)
    _failure(db_session, "report.pdf", XML_PDF_MESSAGE)
    _failure(db_session, "retry.pdf", "Transient error")
    _failure(db_session, "private.pdf", "Invalid", owner="bob")
    _failure(db_session, "delivery.pdf", "Failed", step="upload_to_dropbox")
    page = client.get("/attention/failed")
    assert page.status_code == 200
    assert "Password-protected PDFs" in page.text and "Other processing errors" in page.text
    assert page.text.count("Files incorrectly labelled as PDFs") == 1
    assert "Unpack ZIP archives" in page.text
    assert ZIP_PDF_MESSAGE in page.text and XML_PDF_MESSAGE in page.text
    assert "password required &lt;script&gt;bad()&lt;/script&gt;" in page.text
    assert "private.pdf" not in page.text and "delivery.pdf" not in page.text and "hidden-hash" not in page.text
    assert page.text.count("Try all again") == 1
    assert "Delete all" in page.text and "Yes, delete" in page.text
    with patch("app.utils.cache._get_redis", return_value=None):
        assert 'href="/attention/failed"' in client.get("/").text


@pytest.mark.usefixtures("signed_in")
def test_limit_and_delete_setting(client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cap applies to newest entries before folding, and deletion can be disabled."""
    monkeypatch.setattr(settings, "allow_file_delete", False)
    monkeypatch.setattr("app.utils.attention.FAILED_LIST_LIMIT", 1)
    assert "Nothing failed." in client.get("/attention/failed").text
    _failure(db_session, "old.pdf", "broken")
    _failure(db_session, "latest.pdf", "broken")
    page = client.get("/attention/failed")
    assert "Showing the newest 1 of 2." in page.text
    assert "latest.pdf" in page.text and "old.pdf" not in page.text
    assert "Delete all" not in page.text and "Yes, delete" not in page.text


@pytest.mark.asyncio
async def test_anonymous_redirect() -> None:
    """The login decorator is applied at import time, so reload with auth enabled."""
    from app.views import attention

    with patch("app.auth.AUTH_ENABLED", True):
        guarded = importlib.reload(attention)
    try:
        request = Request({"type": "http", "path": "/attention/failed", "headers": [], "session": {}})
        response = await guarded.failed_documents(request=request, db=Mock())
        assert response.status_code == 302 and response.headers["location"] == "/login"
    finally:
        importlib.reload(attention)


@pytest.mark.usefixtures("signed_in")
def test_viewer_cannot_retry(client: TestClient, db_session: Session) -> None:
    """Visible records from another member require editor permission for either retry."""
    foreign = _failure(db_session, "view.pdf", "Failed", owner="bob")
    ensure_tribe_membership(db_session, tenant_id=foreign.tenant_id, tribe_id=foreign.tribe_id, user_id="alice")
    db_session.commit()
    with patch("app.api.files.process_document") as task:
        assert client.post(f"/api/files/{foreign.id}/reprocess").status_code == 404
        assert client.post("/api/files/bulk-reprocess", json=[foreign.id]).status_code == 404
    task.delay.assert_not_called()
    task.apply_async.assert_not_called()


@pytest.mark.usefixtures("signed_in")
def test_bulk_retry_priority(client: TestClient, db_session: Session) -> None:
    """The work-list priority and account limit follow the document through task fan-out."""
    file = _failure(db_session, "scan.pdf", "Failed")
    with (
        patch("app.api.files._reprocess_source_path", return_value="scan.pdf"),
        patch("app.api.files.process_document.apply_async", return_value=Mock(id="queued")) as publish,
    ):
        response = client.post("/api/files/bulk-reprocess", json=[file.id], headers={"X-DocuElevate-Work-List": "1"})
    assert response.status_code == 200 and response.json()["task_ids"] == ["queued"]
    options = publish.call_args.kwargs
    assert options["priority"] == 9
    parent = SimpleNamespace(headers=options["headers"], delivery_info={"priority": 9})
    headers, properties = {}, {"priority": 0}
    inherit_upload_priority(headers, properties, parent)
    assert properties["priority"] == 9
    assert headers["work_list_owner"] == parent.headers["work_list_owner"]


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.usefixtures("signed_in")
def test_delete_with_processing_history(client: TestClient, db_session: Session, bulk: bool) -> None:
    """The delete actions work with enforced foreign keys and preserve unrelated processing history."""
    db_session.execute(text("PRAGMA foreign_keys = ON"))
    try:
        file_id = _failure(db_session, "failed.pdf", "Failed").id
        other_id = _failure(db_session, "other.pdf", "Failed", owner="bob").id
        db_session.add(ProcessingLog(file_id=file_id, status="failure"))
        db_session.commit()
        with patch.object(settings, "allow_file_delete", True):
            if bulk:
                response = client.post("/api/files/bulk-delete", json=[file_id])
            else:
                response = client.delete(f"/api/files/{file_id}")
            assert response.status_code == 200
            # The history stays with the file while it is in the trash; deleting it for good releases it (#1706)
            response = client.post("/api/trash/delete", json={"file_ids": [file_id]})
        assert response.status_code == 200
        assert db_session.query(FileProcessingStep).one().file_id == other_id
        assert db_session.query(ProcessingLog).one().file_id is None
    finally:
        db_session.rollback()
        db_session.execute(text("PRAGMA foreign_keys = OFF"))


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.usefixtures("signed_in")
def test_delete_history_rollback(client: TestClient, db_session: Session, bulk: bool) -> None:
    """A failed commit or legal hold leaves the failed step and log attached."""
    file = _failure(db_session, "failed.pdf", "Failed")
    file_id = file.id
    db_session.add(ProcessingLog(file_id=file_id, status="failure"))
    db_session.commit()

    def delete_status() -> int:
        if bulk:
            return client.post("/api/files/bulk-delete", json=[file_id]).status_code
        return client.delete(f"/api/files/{file_id}").status_code

    with patch.object(settings, "allow_file_delete", True):
        with patch.object(db_session, "commit", side_effect=RuntimeError("failed commit")):
            assert delete_status() == 500
        assert db_session.query(FileProcessingStep).one().file_id == file_id
        assert db_session.query(ProcessingLog).one().file_id == file_id
        file.legal_hold = True
        db_session.commit()
        assert delete_status() == 409
        assert db_session.query(FileProcessingStep).one().file_id == file_id
        assert db_session.query(ProcessingLog).one().file_id == file_id


def test_bulk_retry_capacity() -> None:
    """An overloaded account waits without blocking a worker."""
    process_document.push_request(headers={"work_list_owner": "account"})
    try:
        with (
            patch("app.utils.upload_concurrency.acquire", side_effect=UploadDestinationCapacityError()) as acquire,
            patch.object(process_document, "retry", side_effect=Retry()) as retry,
            patch.object(process_document, "_run_guarded") as run,
            pytest.raises(Retry),
        ):
            process_document("test.pdf", file_id=1)
        acquire.assert_called_once_with("work-list:account", limit=2)
        assert isinstance(retry.call_args.kwargs["exc"], WorkListCapacityError)
        assert "max_retries" not in retry.call_args.kwargs
        run.assert_not_called()
    finally:
        process_document.pop_request()


@pytest.mark.parametrize("task", [process_document, upload_to_user_integration])
@pytest.mark.parametrize(("waits", "base"), [(0, 30), (1, 60), (4, 300), (5000, 300)])
def test_work_list_wait_never_becomes_a_failure(task, waits: int, base: int) -> None:
    """Hours in line republish the task with its retry budget and headers intact."""
    headers = {"work_list_owner": "account", "bulk_upload": True, "work_list_waits": waits}
    signature = MagicMock()

    def acquire(key: str, **_: object) -> None:
        if key.startswith("work-list:"):
            raise UploadDestinationCapacityError()

    task.push_request(headers=headers, called_directly=False, is_eager=False, retries=3)
    try:
        with (
            patch("app.utils.upload_concurrency.acquire", side_effect=acquire),
            patch.object(task, "signature_from_request", return_value=signature) as republish,
            patch.object(task, "_run_guarded") as run,
            pytest.raises(Retry),
        ):
            task(1, 2)
        run.assert_not_called()
        signature.apply_async.assert_called_once_with()
        options = republish.call_args.kwargs
        assert options["retries"] == 3
        assert options["headers"] == {**headers, "work_list_waits": waits + 1}
        assert int(base * 0.8) <= options["countdown"] <= int(base * 1.2)
    finally:
        task.pop_request()


def test_bulk_retry_respects_file_lifecycle(db_session: Session) -> None:
    """A missing file must still be rejected after acquiring a work-list lease."""
    process_document.push_request(headers={"work_list_owner": "account"})
    try:
        with (
            patch("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind())),
            patch("app.utils.upload_concurrency.acquire") as acquire,
            patch("app.utils.upload_concurrency.release") as release,
        ):
            result = process_document("missing.pdf", file_id=999)
        assert result == {"status": "skipped", "reason": "file_not_found"}
        acquire.assert_called_once_with("work-list:account", limit=2)
        release.assert_called_once_with(acquire.return_value)
    finally:
        process_document.pop_request()
