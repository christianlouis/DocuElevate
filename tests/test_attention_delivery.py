"""The delivery work list uses the start page's scope and changes only the chosen failed uploads."""

import importlib
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, FileShare, IntegrationType, TribeMembership, UserIntegration
from app.utils.attention import build_delivery_list
from app.utils.start_page import attention_counts

pytestmark = pytest.mark.integration
PAGE = "/attention/delivery"
SKIP = "/api/files/skip-delivery"
PERSONAL = "upload_to_user_integration_7"


@pytest.fixture
def signed_in(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Alice and Bob share a Tribe but have separate work lists."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice", "is_admin": True})
    for user in ("alice", "bob"):
        db_session.add(TribeMembership(tenant_id="test", tribe_id="team", user_id=user))
    db_session.commit()


def _file(db: Session, name: str, owner: str = "alice") -> FileRecord:
    file = FileRecord(
        filehash=name,
        original_filename=f"{name}.pdf",
        document_title=name,
        local_filename="test.pdf",
        owner_id=owner,
        tenant_id="test",
        tribe_id="team",
        file_size=2097152,
        ocr_text="private OCR",
        ai_metadata='{"text_before_repair":"private backup"}',
    )
    db.add(file)
    db.flush()
    return file


def _step(db: Session, file: FileRecord, destination: str, error: str, status: str = "failure") -> FileProcessingStep:
    step = FileProcessingStep(file_id=file.id, step_name=destination, status=status, error_message=error)
    db.add(step)
    return step


def _integration(db: Session, owner: str = "alice") -> None:
    db.add(
        UserIntegration(
            id=7,
            owner_id=owner,
            name="Mail station",
            direction="DESTINATION",
            integration_type=IntegrationType.EMAIL,
            paused_at=datetime.now(timezone.utc),
            config='{"public_url_base":"https://test.example"}',
        )
    )


@pytest.mark.usefixtures("signed_in")
def test_grouping_and_scope_match_start_page(db_session: Session) -> None:
    """Count a file once, even when it needs attention at two different destinations."""
    db = db_session
    _integration(db)
    first, second = _file(db, "Invoice"), _file(db, "Contract")
    _step(db, first, PERSONAL, "413")
    _step(db, first, "upload_to_google_drive", "Connection refused")
    _step(db, second, PERSONAL, "exceeds the SMTP size limit")
    _step(db, second, "upload_to_google_drive", "Unrecognised response")
    _step(db, _file(db, "Letter"), PERSONAL, "authentication failed")
    _step(db, _file(db, "Other", "bob"), PERSONAL, "timeout")
    _step(db, _file(db, "Good"), PERSONAL, "", "success")
    _step(db, _file(db, "Wrong prefix"), "uploadXtoYfoo", "timeout")
    for state in ("failure", "in_progress"):
        excluded = _file(db, state)
        _step(db, excluded, PERSONAL, "timeout")
        _step(db, excluded, "extract_text", "broken", state)
    db.commit()
    request = Request({"type": "http", "headers": []})
    with patch("app.utils.start_page.cache_get", return_value=None), patch("app.utils.start_page.cache_set"):
        assert attention_counts(db, request, "alice")["delivery_incomplete"] == 3
    statements = Mock()
    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", statements)
    try:
        result = build_delivery_list(db, request, "alice")
    finally:
        event.remove(engine, "before_cursor_execute", statements)
    assert statements.call_count == 4
    assert result["total"] == result["shown"] == 3
    # The newest document failed only at the mail destination.
    mail, drive = result["destinations"]
    assert drive["label"] == "Google Drive" and drive["integration_id"] is None
    assert [group["cause"] for group in drive["causes"]] == ["unreachable", "other"]
    assert mail["label"] == "Mail station" and mail["paused"] and mail["integration_id"] == 7
    assert mail["key"] == PERSONAL and mail["count"] == 3
    large, sign_in = mail["causes"]
    assert sign_in["cause"] == "sign_in"
    assert large["cause"] == "too_large" and large["count"] == 2
    assert large["file_ids"] == [second.id, first.id]
    assert large["documents"][0]["name"] == "Contract"
    assert "private" not in repr(result)


@pytest.mark.usefixtures("signed_in")
def test_newest_documents_only(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.utils.attention.DELIVERY_LIST_LIMIT", 2)
    for name in ("Old", "Recent", "Newest"):
        _step(db_session, _file(db_session, name), "upload_to_s3", "timeout")
    db_session.commit()
    result = build_delivery_list(db_session, Request({"type": "http"}), "alice")
    assert result["total"] == 3 and result["shown"] == 2
    assert [doc["name"] for doc in result["destinations"][0]["causes"][0]["documents"]] == ["Newest", "Recent"]


@pytest.mark.usefixtures("signed_in")
def test_unknown_personal_destination_never_discloses_name_or_error(client: TestClient, db_session: Session) -> None:
    _integration(db_session, "bob")
    _step(db_session, _file(db_session, "Own document"), PERSONAL, "Mail station credentials rejected")
    db_session.commit()
    page = client.get(PAGE)
    assert page.status_code == 200 and "Destination unavailable" in page.text
    assert "Mail station" not in page.text and "credentials rejected" not in page.text
    assert "Skip this destination" in page.text and "Reconnect" not in page.text
    dest = page.context["delivery"]["destinations"][0]
    assert dest["integration_id"] is None and not dest["paused"]


@pytest.mark.usefixtures("signed_in")
def test_skip_changes_only_failed_steps_and_clears_the_counter(client: TestClient, db_session: Session) -> None:
    db = db_session
    one, two = _file(db, "One"), _file(db, "Two")
    skipped = _step(db, one, "upload_to_s3", "timeout")
    _step(db, two, "upload_to_s3", "failed")
    left = _step(db, two, "upload_to_dropbox", "timeout")
    others = [_step(db, _file(db, key), "upload_to_s3", "untouched", key) for key in ("success", "pending", "skipped")]
    db.commit()
    ids = [one.id, two.id, one.id, *(step.file_id for step in others)]
    body = {"destination": "upload_to_s3", "file_ids": ids}
    with patch("app.api.files.invalidate_attention_counts") as invalidate:
        response = client.post(SKIP, json=body)
        assert response.status_code == 200 and response.json()["skipped_ids"] == [one.id, two.id]
        assert client.post(SKIP, json=body).json() == {"skipped_ids": []}
        invalidate.assert_called_once_with("alice")
    db.refresh(skipped)
    assert skipped.status == "skipped" and skipped.completed_at
    assert skipped.error_message == f"Skipped by alice on {skipped.completed_at.date()}"
    assert left.status == "failure" and all(step.error_message == "untouched" for step in others)
    assert client.get(PAGE).context["delivery"]["total"] == 1
    assert client.post(SKIP, json={"file_ids": [two.id], "destination": "upload_to_dropbox"}).status_code == 200
    assert "Everything was filed everywhere." in client.get(PAGE).text


@pytest.mark.usefixtures("signed_in")
def test_skip_rejects_foreign_missing_and_unauthorized_documents(client: TestClient, db_session: Session) -> None:
    mine, foreign = _file(db_session, "One"), _file(db_session, "Foreign", "bob")
    db_session.add(FileShare(file_id=foreign.id, owner_id="bob", shared_with_user_id="alice", role="editor"))
    old = [_step(db_session, file, PERSONAL, "timeout") for file in (mine, foreign)]
    db_session.commit()
    with patch("app.api.files.invalidate_attention_counts") as invalidate:
        for ids in ([mine.id, foreign.id], [999999], [mine.id, 2**63]):
            assert client.post(SKIP, json={"file_ids": ids, "destination": PERSONAL}).status_code == 404
        assert client.post(SKIP, json={"file_ids": [mine.id], "destination": "upload_to_s3"}).status_code == 404
        with patch("app.api.files.has_file_role", return_value=False):
            assert client.post(SKIP, json={"file_ids": [mine.id], "destination": PERSONAL}).status_code == 404
        for ids in ([], [True], [-1], list(range(1, 502))):
            assert client.post(SKIP, json={"file_ids": ids, "destination": PERSONAL}).status_code == 422
        assert client.post(SKIP, json={"file_ids": [mine.id], "destination": "extract_text"}).status_code == 422
        invalidate.assert_not_called()
    for step in old:
        db_session.refresh(step)
        assert step.status == "failure"


@pytest.mark.usefixtures("signed_in")
def test_page_actions_and_tile(client: TestClient, db_session: Session) -> None:
    _integration(db_session)
    document = _file(db_session, "Monthly statement")
    _step(db_session, document, PERSONAL, "size limit <script>bad()</script>")
    _step(db_session, _file(db_session, "Another"), PERSONAL, "too large")
    _step(db_session, _file(db_session, "Bill"), "upload_to_dropbox", "401")
    _step(db_session, _file(db_session, "Foreign", "bob"), PERSONAL, "timeout")
    db_session.commit()
    html = client.get(PAGE).text
    assert "Monthly statement" in html and f'href="/files/{document.id}"' in html
    assert "size limit &lt;script&gt;" in html and "<script>bad()" not in html
    assert "Foreign" not in html and "private backup" not in html
    assert "Send smaller copy" in html and "Send a link instead" in html and "Send in parts" in html
    assert "Reconnect" in html and 'href="/integrations"' in html
    assert "Skip this destination" in html and "/static/js/list-return.js" in html
    assert (
        "shrink"
        in client.get(f"/api/files/{document.id}/delivery-options", params={"destination": PERSONAL}).json()["modes"]
    )
    with (
        patch("app.views.general.get_provider_status", return_value={}),
        patch("app.views.general.validate_storage_configs", return_value={}),
        patch("app.utils.settings_service.get_setting_from_db", return_value="1"),
        patch("app.utils.start_page.cache_get", return_value=None),
        patch("app.utils.start_page.cache_set"),
    ):
        assert 'href="/attention/delivery"' in client.get("/").text


@pytest.mark.asyncio
async def test_anonymous_redirect() -> None:
    from app.views import attention

    with patch("app.auth.AUTH_ENABLED", True):
        guarded = importlib.reload(attention)
    try:
        request = Request({"type": "http", "path": PAGE, "headers": [], "session": {}})
        response = await guarded.delivery_documents(request=request, db=Mock())
        assert response.status_code == 302 and response.headers["location"] == "/login"
    finally:
        importlib.reload(attention)
