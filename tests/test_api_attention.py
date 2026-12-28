"""The JSON work lists mirror the web pages and never leak another owner's documents."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentReviewItem, FileProcessingStep, FileRecord
from app.utils.attention import (
    build_delivery_list,
    build_failed_list,
    classify_delivery_failure,
    short_delivery_error,
)
from app.utils.attention_items import produce_delivery, produce_review
from app.utils.tribe_scope import ensure_document_scope


def _file(db: Session, name: str, error: str, step: str = "check_text", owner: str = "alice") -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=name,
        original_filename=name,
        local_filename="test.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1024,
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
    monkeypatch.setattr("app.utils.start_page.cache_get", lambda key: None)
    monkeypatch.setattr("app.utils.start_page.cache_set", lambda *args, **kwargs: None)


def test_requires_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """The decorator is a no-op in the test environment, so rebuild the router with auth enabled."""
    import importlib

    from fastapi import FastAPI
    from starlette.middleware.sessions import SessionMiddleware

    import app.api.attention as module
    from app import auth

    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    reloaded = importlib.reload(module)
    try:
        api = FastAPI()
        api.include_router(reloaded.router, prefix="/api")
        api.add_middleware(SessionMiddleware, secret_key="x" * 32)
        with TestClient(api) as plain:
            for path in ("summary", "failed", "delivery"):
                assert plain.get(f"/api/attention/{path}").status_code == 401
    finally:
        monkeypatch.undo()
        importlib.reload(module)


@pytest.mark.usefixtures("signed_in")
def test_failed_groups_match_web_list_and_scope(client: TestClient, db_session: Session) -> None:
    _file(db_session, "locked.pdf", "Password required")
    _file(db_session, "retry.pdf", "Transient")
    _file(db_session, "bob.pdf", "Transient", owner="bob")
    expected = build_failed_list(db_session, Request({"type": "http"}), "alice")
    data = client.get("/api/attention/failed").json()
    assert [g["cause"] for g in data["groups"]] == [g["cause"] for g in expected["groups"]] == ["password", "other"]
    assert data["groups"][0]["actions"] == ["unlock"]
    assert data["groups"][1]["actions"] == ["retry", "reprocess"]
    assert data["groups"][0]["title"] == "Password-protected PDFs"
    names = [f["filename"] for g in data["groups"] for f in g["files"]]
    assert sorted(names) == ["locked.pdf", "retry.pdf"]
    assert data["total"] == 2


@pytest.mark.usefixtures("signed_in")
def test_paging_and_page_size_cap(client: TestClient, db_session: Session) -> None:
    for index in range(3):
        _file(db_session, f"f{index}.pdf", "Transient")
    first = client.get("/api/attention/failed?page=1&page_size=2").json()
    second = client.get("/api/attention/failed?page=2&page_size=2").json()
    assert len(first["groups"][0]["files"]) == 2 and len(second["groups"][0]["files"]) == 1
    assert client.get("/api/attention/failed?page_size=500").json()["page_size"] == 100


@pytest.mark.usefixtures("signed_in")
def test_delivery_groups_and_summary(client: TestClient, db_session: Session) -> None:
    sent = _file(db_session, "sent.pdf", "401 unauthorized", step="upload_to_dropbox")
    _file(db_session, "foreign.pdf", "401 unauthorized", step="upload_to_dropbox", owner="bob")
    reviewed = _file(db_session, "r.pdf", "x", step="upload_to_dropbox")
    review = DocumentReviewItem(file_id=reviewed.id, status="pending", reason="low", confidence_score=1)
    db_session.add(review)
    db_session.commit()
    expected = build_delivery_list(db_session, Request({"type": "http"}), "alice")
    data = client.get("/api/attention/delivery").json()
    assert data["total"] == expected["total"] == 2
    group = data["groups"][0]
    assert group["destination"]["type"] == "dropbox" and group["actions"] == ["resend", "skip"]
    assert sent.id in [f["id"] for g in data["groups"] for f in g["files"]]
    assert group["file_ids"] == [sent.id] and group["hint"] and group["files"][0]["error"] == ""
    other = data["groups"][1]
    assert other["cause"] == "other" and other["files"][0]["error"] == "x"
    assert "foreign.pdf" not in str(data)
    produce_review(db_session, reviewed, review)
    produce_delivery(db_session, sent.id, "upload_to_dropbox")
    old = _file(db_session, "old.pdf", "x", step="upload_to_dropbox")
    old.created_at = datetime.now(timezone.utc) - timedelta(days=60)
    produce_delivery(db_session, old.id, "upload_to_dropbox")  # can wait, so nothing counts it
    db_session.commit()
    summary = client.get("/api/attention/summary").json()
    assert summary == {
        "failed": 0,
        "failed_new": 0,
        "delivery": 1,
        "review": 1,
        "questions": 0,
        "other": 0,
        "mails": 0,
    }
    # The app's lists hold exactly what the summary counts, and say that others can wait.
    asked = client.get("/api/attention/delivery?asked=true").json()
    assert [group["file_ids"] for group in asked["groups"]] == [[sent.id]]
    assert (asked["total"], asked["more"], data["more"]) == (1, True, False)
    checks = client.get("/api/attention/review").json()
    assert [row["file_id"] for row in checks["items"]] == [reviewed.id] and not checks["more"]
    assert checks["items"][0]["why"] and checks["items"][0]["question_id"]


@pytest.mark.usefixtures("signed_in")
def test_the_list_of_checks_never_shows_letters_of_others(client: TestClient, db_session: Session) -> None:
    theirs = _file(db_session, "secret.pdf", "x", step="upload_to_dropbox", owner="bob")
    review = DocumentReviewItem(file_id=theirs.id, status="pending", reason="low", confidence_score=1)
    db_session.add(review)
    db_session.flush()
    produce_review(db_session, theirs, review)
    db_session.commit()
    answer = client.get("/api/attention/review")
    assert answer.json() == {"total": 0, "more": False, "items": []} and "secret" not in answer.text


@pytest.mark.usefixtures("signed_in")
def test_only_what_failed_lately_is_new(client: TestClient, db_session: Session) -> None:
    for name, days in (("new.pdf", 1), ("old.pdf", 60)):
        file = _file(db_session, name, "x", step="extract_text")
        file.created_at = datetime.now(timezone.utc) - timedelta(days=days)
    db_session.commit()
    summary = client.get("/api/attention/summary").json()
    assert (summary["failed"], summary["failed_new"]) == (2, 1)


@pytest.mark.usefixtures("signed_in")
def test_a_group_lists_all_its_documents_and_a_retired_destination_can_only_be_skipped(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sending to a destination that is gone never works, so the app must not offer it."""
    ids = [_file(db_session, f"{n}.pdf", "503", step="upload_to_nextcloud").id for n in range(3)]
    db_session.commit()
    group = client.get("/api/attention/delivery?page_size=1").json()["groups"][0]
    assert group["cause"] == "unreachable" and group["actions"] == ["resend", "skip"]
    assert len(group["files"]) == 1 and sorted(group["file_ids"]) == ids
    monkeypatch.setattr(settings, "strict_user_destination_routing", True)
    group = client.get("/api/attention/delivery").json()["groups"][0]
    assert group["cause"] == "gone" and group["actions"] == ["skip"]
    answer = client.post("/api/files/skip-delivery", json={"file_ids": ids, "destination": "upload_to_nextcloud"})
    assert sorted(answer.json()["skipped_ids"]) == ids
    assert client.get("/api/attention/delivery").json()["total"] == 0


@pytest.mark.parametrize(
    ("message", "cause"),
    [
        ("Step timeout after 600 seconds. Started at 2026-06-02 14:11:47.401403", "unreachable"),
        ("2026-401-Invoice.pdf: Paperless processing failed", "other"),
        ("HTTP 401", "sign_in"),
        ("Upload failed: 413 Request Entity", "too_large"),
    ],
)
def test_a_status_code_must_stand_alone(message: str, cause: str) -> None:
    assert classify_delivery_failure(message) == cause


def test_short_delivery_error_is_one_short_line() -> None:
    text = short_delivery_error("Upload to NOTION 'My notes' failed: Request\n  failed (HTTP 400)")
    assert text == "Request failed (HTTP 400)"
    assert len(short_delivery_error("x" * 500)) == 200
