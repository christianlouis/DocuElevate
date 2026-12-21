"""Review pagination, privacy and actions from the owner's work list."""

import importlib
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentReviewItem, FileRecord, FileShare, TribeMembership
from app.utils.start_page import build_start_page

pytestmark = pytest.mark.integration
QUEUE = "/api/review-queue/"
PAGE = "/attention/review"


@pytest.fixture
def signed_in(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Alice can see other Tribe members' documents, but reviews only her own."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice", "is_admin": True})
    for user in ("alice", "bob"):
        db_session.add(TribeMembership(user_id=user, tenant_id="test", tribe_id="team"))
    db_session.commit()


def _review(
    db: Session,
    name: str,
    confidence: int | None = 45,
    *,
    owner: str = "alice",
    status: str = "pending",
    text: str | None = "sensitive OCR",
    reason: str = "Low confidence",
) -> DocumentReviewItem:
    file = FileRecord(
        filehash=name,
        document_title=name,
        original_filename=f"{name}.pdf",
        owner_id=owner,
        tenant_id="test",
        tribe_id="team",
        local_filename="test.pdf",
        file_size=20,
        ocr_text=text,
        ai_metadata=json.dumps(
            {
                "document_type": "Unknown",
                "absender": "Sender <script>bad()</script>",
                "empfaenger": "A. Example",
                "filename": "2026-03-05_invoice.pdf",
                "text_before_repair": "private text history",
            }
        ),
    )
    db.add(file)
    db.flush()
    item = DocumentReviewItem(
        file_id=file.id,
        status=status,
        confidence_score=confidence,
        reason=reason,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=file.id),
    )
    db.add(item)
    db.flush()
    return item


@pytest.mark.usefixtures("signed_in")
def test_sort_offset_and_real_total(client: TestClient, db_session: Session) -> None:
    """All four orders are stable and never include a neighbour's review."""
    a, b, c = [_review(db_session, name, score) for name, score in (("A", 45), ("B", 5), ("C", 40))]
    _review(db_session, "Foreign", owner="bob")
    _review(db_session, "Closed", status="resolved")
    db_session.commit()
    orders = {
        "newest": [c, b, a],
        "oldest": [a, b, c],
        "confidence_asc": [b, c, a],
        "confidence_desc": [a, c, b],
    }
    for sort, expected in orders.items():
        page = client.get(QUEUE, params={"sort": sort}).json()
        assert [x["id"] for x in page["items"]] == [x.id for x in expected]
    data = client.get(QUEUE, params={"limit": 1, "offset": 1}).json()
    assert data["total"] == 3 and len(data["items"]) == 1
    file = data["items"][0]["file"]
    assert file["document_title"] == "B" and file["has_text"] is True
    assert file["ai_metadata"]["date"] == "2026-03-05"
    assert file["ai_metadata"]["empfaenger"] == "A. Example"
    assert "private text history" not in str(file) and "sensitive OCR" not in str(file)
    assert client.get(QUEUE + "?offset=50").json()["items"] == []
    assert client.get(QUEUE + "?offset=-1").status_code == 422
    assert client.get(QUEUE + "?sort=unsupported").status_code == 422


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize("status", ["resolved", "dismissed"])
def test_bulk_changes_only_pending_owned_items(client: TestClient, db_session: Session, status: str) -> None:
    """Even an explicitly shared editable document stays outside the owner's bulk action."""
    one, two = _review(db_session, "One"), _review(db_session, "Two")
    foreign = _review(db_session, "Foreign", owner="bob")
    closed = _review(db_session, "Closed", status="dismissed")
    db_session.add(FileShare(file_id=foreign.file_id, owner_id="bob", shared_with_user_id="alice", role="editor"))
    db_session.commit()
    payload = {"item_ids": [one.id, two.id, one.id, closed.id, foreign.id, 99999], "status": status}
    with patch("app.api.review_queue.invalidate_attention_counts") as invalidate:
        response = client.post(QUEUE + "bulk-resolve", json=payload)
        invalidate.assert_called_once_with("alice")
    assert response.status_code == 200 and response.json()["changed_ids"] == [one.id, two.id]
    for item in (one, two):
        db_session.refresh(item)
        assert item.status == status and item.resolved_by == "alice" and item.resolved_at is not None
    assert foreign.status == "pending" and foreign.resolved_by is None
    assert closed.status == "dismissed" and closed.resolved_at is None
    with patch("app.api.review_queue.invalidate_attention_counts") as invalidate:
        assert client.post(QUEUE + "bulk-resolve", json=payload).json()["changed_ids"] == []
        invalidate.assert_not_called()
    assert "Nothing waits for your review." in client.get(PAGE).text
    for ids in ([], list(range(1, 202)), [True], [-1]):
        assert client.post(QUEUE + "bulk-resolve", json={"item_ids": ids, "status": status}).status_code == 422
    assert client.post(QUEUE + "bulk-resolve", json={"item_ids": [one.id], "status": "pending"}).status_code == 422


@pytest.mark.usefixtures("signed_in")
def test_shared_editor_cannot_close_a_foreign_review_directly(client: TestClient, db_session: Session) -> None:
    """Keep the editor's file permissions separate from access to the owner's queue."""
    foreign = _review(db_session, "Shared", owner="bob")
    db_session.add(FileShare(file_id=foreign.file_id, owner_id="bob", shared_with_user_id="alice", role="editor"))
    db_session.commit()
    assert client.get(QUEUE).json()["total"] == 0
    with patch("app.api.review_queue.invalidate_attention_counts") as invalidate:
        for item_id in (foreign.id, 99999):
            assert client.post(QUEUE + f"{item_id}/resolve", json={"status": "dismissed"}).status_code == 404
        invalidate.assert_not_called()
    db_session.refresh(foreign)
    assert foreign.status == "pending"
    with patch("app.api.files.invalidate_attention_counts") as invalidate:
        url = f"/api/files/{foreign.file_id}/metadata"
        assert client.patch(url, json={"title": "Checked"}).status_code == 200
        invalidate.assert_called_once_with("bob")
        assert client.patch(url, json={"title": "Updated"}).status_code == 200
        invalidate.assert_called_once_with("bob")
    db_session.refresh(foreign)
    assert foreign.status == "resolved" and foreign.resolved_by == "alice"


@pytest.mark.usefixtures("signed_in")
def test_review_count_stays_live_and_actions_invalidate_the_owner_key(client: TestClient, db_session: Session) -> None:
    """Reprocessing keeps a review pending. Closing it immediately updates the start page."""
    pending = _review(db_session, "Pending")
    _review(db_session, "Foreign", owner="bob")
    db_session.commit()
    request = Request({"type": "http", "headers": []})
    cached = {"failed": 2, "delivery_incomplete": 1}
    with (
        patch("app.utils.start_page.cache_get", return_value=cached) as read,
        patch("app.utils.start_page.cache_delete") as reset,
        patch("app.api.files._reprocess_source_path", return_value="sample.pdf"),
        patch("app.api.files.process_document.delay", return_value=Mock(id="queued")),
    ):
        attention = build_start_page(db_session, request, "alice", None, 1)["attention"]
        assert attention["review_count"] == 1 and attention["total"] == 4
        key = read.call_args.args[0]
        assert client.post(f"/api/files/{pending.file_id}/reprocess").status_code == 200
        reset.assert_called_once_with(key)
        reset.reset_mock()
        assert client.get(QUEUE).json()["total"] == 1
        url = QUEUE + f"{pending.id}/resolve"
        assert client.post(url, json={}).status_code == 200
        assert client.post(url, json={}).status_code == 409
        reset.assert_called_once_with(key)
        attention = build_start_page(db_session, request, "alice", None, 1)["attention"]
        assert attention["review_count"] == 0 and attention["total"] == 3


@pytest.mark.usefixtures("signed_in")
def test_filtered_review_actions_and_scoping(client: TestClient, db_session: Session) -> None:
    """The review groups use both confidence and text, and manual correction removes the row."""
    zero = _review(db_session, "Unclear invoice", 0)
    blank = _review(db_session, "Blank scan", 65, text=" \t\n")
    _review(db_session, "Faint writing", 21, reason="text_unreadable")
    _review(db_session, "Signed letter", None)
    _review(db_session, "Foreign", owner="bob")
    _review(db_session, "Closed", status="resolved")
    db_session.commit()
    response = client.get(PAGE)
    assert response.status_code == 200
    html = response.text
    assert response.context["counts"] == {"all": 4, "nothing": 2, "unsure": 2}
    assert "Foreign" not in html and "Closed" not in html
    assert "Text recognition could not recover readable text." in html
    assert "Sender &lt;script&gt;" in html and "<script>bad()" not in html
    assert "not recognised" in html and '"document_type": "Unknown"' not in html
    assert "private text history" not in html
    assert f'href="/files/{zero.file_id}"' in html
    assert f'href="/files/{blank.file_id}/preview/processed" target="_blank"' in html
    assert "/static/js/list-return.js" in html and "metadataForm(" in html
    assert "Correct" in html and "Looks right" in html and "Not needed" in html
    nothing = client.get(PAGE + "?group=nothing").text
    assert "Blank scan" in nothing and "Unclear invoice" in nothing and "Signed letter" not in nothing
    assert nothing.index("Process again") < nothing.rindex("Looks right")
    unsure = client.get(PAGE + "?group=unsure").text
    assert "Signed letter" in unsure and "Faint writing" in unsure and "Blank scan" not in unsure
    assert client.patch(f"/api/files/{zero.file_id}/metadata", json={"title": "Checked"}).status_code == 200
    assert "Unclear invoice" not in client.get(PAGE).text


@pytest.mark.usefixtures("signed_in")
def test_pagination_and_home_links(client: TestClient, db_session: Session) -> None:
    """The home links and page navigation reach every pending document."""
    items = [_review(db_session, f"Bill {i:02d}") for i in range(26)]
    db_session.commit()
    first = client.get(PAGE + "?group=unsure&sort=oldest")
    assert len(first.context["reviews"]) == 25
    assert "group=unsure&amp;sort=oldest&amp;page=2" in first.text
    last = client.get(PAGE + "?group=unsure&sort=oldest&page=2")
    assert len(last.context["reviews"]) == 1 and "Bill 25" in last.text
    with (
        patch("app.views.general.get_provider_status", return_value={}),
        patch("app.views.general.validate_storage_configs", return_value={}),
        patch("app.utils.settings_service.get_setting_from_db", return_value="1"),
    ):
        home = client.get("/").text
    # The start page card (#1623) leads to the review list and shows the total.
    card = home.split('id="start-task-review"', 1)[1].split("</article>", 1)[0]
    assert 'href="/attention/review"' in card and ">26<" in card.replace(" ", "").replace("\n", "")
    assert client.post(QUEUE + f"{items[-1].id}/resolve", json={}).status_code == 200
    assert client.get(PAGE + "?page=2").context["page"] == 1


@pytest.mark.asyncio
async def test_anonymous_redirect() -> None:
    """Apply the login decorator at import time as in an auth-enabled instance."""
    from app.views import attention

    with patch("app.auth.AUTH_ENABLED", True):
        guarded = importlib.reload(attention)
    try:
        request = Request({"type": "http", "path": PAGE, "headers": [], "session": {}})
        response = await guarded.review_documents(request=request, db=Mock())
        assert response.status_code == 302 and response.headers["location"] == "/login"
    finally:
        importlib.reload(attention)
