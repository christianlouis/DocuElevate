"""Verify the start page SQL budget, list parity and cache scope."""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentReviewItem, FileProcessingStep, FileRecord
from app.utils import cache
from app.utils.file_queries import apply_status_filter
from app.utils.start_page import attention_counts, own_files
from app.utils.tribe_scope import ensure_document_scope


@pytest.fixture
def redis_cache(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Keep Redis serialization and key handling, with a fresh store per test."""
    data: dict[str, str] = {}
    client = Mock()
    client.get.side_effect = data.get
    client.setex.side_effect = lambda key, ttl, value: data.update({key: value})
    client.delete.side_effect = lambda key: data.pop(key, None)
    monkeypatch.setattr(cache, "_get_redis", lambda: client)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "stripe_secret_key", None)
    return client


@contextmanager
def _statements(db: Session) -> Iterator[list[str]]:
    """Record SQL on the test database for exactly one request or operation."""
    queries: list[str] = []

    def collect(_conn, _cursor, statement: str, _params, _context, _many) -> None:
        queries.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", collect)
    try:
        yield queries
    finally:
        event.remove(engine, "before_cursor_execute", collect)


def _document(db: Session, owner: str, *, duplicate: bool = False, **steps: str) -> int:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash="synthetic",
        local_filename="test.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=10,
        is_duplicate=duplicate,
    )
    db.add(record)
    db.flush()
    for name, status in steps.items():
        db.add(FileProcessingStep(file_id=record.id, step_name=name, status=status))
    return record.id


@pytest.mark.parametrize("deduplication", [True, False])
def test_attention_counts_match_lists(db_session: Session, redis_cache: Mock, deduplication: bool) -> None:
    """Count each file once and match the precedence and exclusions of both filters."""
    db = db_session
    _document(db, "alice", check_text="failure", extract_text="failure", upload_to_s3="failure")
    _document(db, "alice", duplicate=True, check_text="failure", upload_to_s3="in_progress")
    _document(db, "alice", duplicate=True, upload_to_s3="failure")
    _document(db, "alice", upload_to_s3="failure", upload_to_dropbox="failure", poll_task="in_progress")
    _document(db, "alice", upload_to_s3="failure", upload_to_dropbox="in_progress")
    _document(db, "alice", upload_to_s3="failure", extract_text="in_progress")
    _document(db, "alice", upload_to_s3="skipped", extract_text="success")
    _document(db, "alice", check_for_duplicates="failure", upload_to_s3="failure")
    _document(db, "alice", poll_task="failure", uploadXtoYs3="failure")
    _document(db, "alice")
    _document(db, "bob", check_text="failure")
    db.commit()
    request = Request({"type": "http", "headers": []})
    with (
        patch.object(settings, "enable_deduplication", deduplication),
        patch("app.auth.get_current_user", return_value={"sub": "alice"}),
    ):
        base = own_files(db.query(FileRecord), request, "alice")
        expected = {key: apply_status_filter(base, db, key).count() for key in ("failed", "delivery_incomplete")}
        with _statements(db) as statements:
            actual = attention_counts(db, request, "alice")
    assert len(statements) == 1
    assert actual.pop("failed_new") == actual["failed"]  # all of them arrived just now
    assert actual == expected
    assert actual == {
        "failed": 3 if deduplication else 2,
        "delivery_incomplete": 1 if deduplication else 2,
    }


def _home(client: TestClient, db: Session, owner: str) -> list[str]:
    with patch("app.auth.get_current_user", return_value={"sub": owner}), _statements(db) as queries:
        response = client.get("/", follow_redirects=False)
    assert response.status_code == 200
    assert "We could not load your tasks." not in response.text
    assert ('id="start-task-review"' in response.text) == (owner == "alice")
    return queries


def test_start_page_sql_budget(client: TestClient, db_session: Session, redis_cache: Mock) -> None:
    """A populated account stays within the measured SQL budget and reuses both caches."""
    file_id = _document(db_session, "alice", check_text="failure")
    db_session.add(DocumentReviewItem(file_id=file_id, reason="low", status="pending"))
    db_session.commit()
    with (
        patch("app.views.general.get_provider_status", return_value={}) as providers,
        patch("app.views.general.validate_storage_configs", return_value={}) as storage,
    ):
        cold = _home(client, db_session, "alice")
        warm = _home(client, db_session, "alice")
        _home(client, db_session, "bob")
    # 13 before the task cards (#1623); the Tribe card adds one query, the removed
    # recent list, review preview and number tiles save three (measured: 11 cold, 9 warm).
    # The card about fixed years (#1601) adds one small query on the own destinations.
    # Open suggestions of payments and receipts (#1806) are one more, grouped by year.
    # New storages that wait for an answer about existing documents are one small query on the own rows.
    # Dates without a letter, such as the last day to cancel (#2139), are one small query on the own rows.
    assert len(cold) <= 16  # one of them is the own look of the instance and the Tribe (#1442)
    assert len(warm) < len(cold)
    assert sorted(call.args[1] for call in redis_cache.setex.call_args_list) == [30, 30, 30, 30, 60]
    providers.assert_called_once()
    storage.assert_called_once()


def test_redelivery_invalidates_counts(client: TestClient, db_session: Session, redis_cache: Mock) -> None:
    """When a failed delivery is queued again its tile updates on the next visit."""
    file_id = _document(db_session, "alice", upload_to_s3="failure")
    db_session.commit()
    request = Request({"type": "http", "headers": []})
    with (
        patch("app.auth.get_current_user", return_value={"sub": "alice"}),
        patch("app.api.files._queue_upload_retry", return_value={"task_id": "queued"}),
    ):
        assert attention_counts(db_session, request, "alice")["delivery_incomplete"] == 1
        response = client.post("/api/files/bulk-redeliver", json={"file_ids": [file_id]})
        assert response.status_code == 200
        assert attention_counts(db_session, request, "alice")["delivery_incomplete"] == 0


def test_start_page_survives_cache_outage(client: TestClient, db_session: Session, redis_cache: Mock) -> None:
    """Redis failures leave the real counts visible."""
    _document(db_session, "alice", check_text="failure")
    db_session.commit()
    redis_cache.get.side_effect = ConnectionError()
    redis_cache.setex.side_effect = ConnectionError()
    _home(client, db_session, "alice")
