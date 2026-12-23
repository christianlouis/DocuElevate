"""Push for documents that need the user: review and failed delivery (app/utils/attention_push.py)."""

import datetime as dt
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.review_queue import enqueue_low_confidence_review
from app.database import Base
from app.models import (
    AttentionItem,
    DocumentReviewItem,
    FileProcessingStep,
    FileRecord,
    UserNotificationPreference,
)
from app.utils import attention_push
from app.utils.attention_items import produce_delivery, produce_pending_review
from app.utils.user_notification import EVENT_DELIVERY_FAILED, EVENT_NEEDS_REVIEW, USER_EVENT_LABELS

OWNER = "owner@example.com"


class FakeRedis:
    """Just enough of Redis for ``SET key value NX EX``."""

    def __init__(self) -> None:
        self.keys: set[str] = set()

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True


@pytest.fixture()
def session_factory():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    yield sessionmaker(bind=engine)
    Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def env(session_factory):
    """Patch the database, Redis and the push sender; yield (factory, fake redis, push mock)."""
    fake = FakeRedis()
    push = MagicMock()
    with (
        patch.object(attention_push, "SessionLocal", session_factory),
        patch.object(attention_push, "_redis", return_value=fake),
        patch("app.utils.push_notification.send_push_to_owner", push),
    ):
        yield session_factory, fake, push


def _file(db, name="secret-invoice.pdf", owner=OWNER) -> FileRecord:
    record = FileRecord(filehash=name, original_filename=name, local_filename=name, file_size=1, owner_id=owner)
    db.add(record)
    db.commit()
    return record


def test_new_events_are_listed_for_the_preferences_api():
    assert EVENT_NEEDS_REVIEW in USER_EVENT_LABELS
    assert EVENT_DELIVERY_FAILED in USER_EVENT_LABELS


def test_review_push_has_counts_and_list_but_no_filename(env):
    factory, _, push = env
    with factory() as db:
        record = _file(db)
        db.add(DocumentReviewItem(file_id=record.id, reason="x", status="pending", created_by="system"))
        db.commit()
        file_id = record.id
    assert attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, file_id) is True
    kwargs = push.call_args.kwargs
    assert kwargs["owner_id"] == OWNER
    assert kwargs["data"] == {"event_type": EVENT_NEEDS_REVIEW, "file_id": file_id, "list": "review"}
    assert "1" in kwargs["body"]
    assert "secret-invoice" not in kwargs["title"] + kwargs["body"]


def test_thirty_events_in_the_window_give_one_push(env):
    factory, _, push = env
    with factory() as db:
        for index in range(30):
            record = _file(db, f"scan-{index}.pdf")
            db.add(DocumentReviewItem(file_id=record.id, reason="x", status="pending", created_by="system"))
        db.commit()
    results = [attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, i) for i in range(1, 31)]
    assert results.count(True) == 1
    assert push.call_count == 1


def test_window_is_per_event_type_and_per_owner(env):
    _, _, push = env
    assert attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, 1)
    assert attention_push.notify_attention(OWNER, EVENT_DELIVERY_FAILED, 1)
    assert attention_push.notify_attention("other@example.com", EVENT_NEEDS_REVIEW, 2)
    assert push.call_count == 3


def test_delivery_count_only_counts_the_owners_failed_uploads(env):
    factory, _, push = env
    with factory() as db:
        mine = _file(db, "a.pdf")
        theirs = _file(db, "b.pdf", owner="other@example.com")
        for record in (mine, theirs):
            db.add(FileProcessingStep(file_id=record.id, step_name="upload_to_dropbox", status="failure"))
        db.commit()
        file_id = mine.id
    attention_push.notify_attention(OWNER, EVENT_DELIVERY_FAILED, file_id)
    assert push.call_args.kwargs["body"].startswith("1 document")
    assert push.call_args.kwargs["data"]["list"] == "delivery"


def test_nothing_is_sent_when_redis_is_unreachable(env):
    _, _, push = env
    with patch.object(attention_push, "_redis", side_effect=ConnectionError("down")):
        assert attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, 1) is False
    push.assert_not_called()


def test_turning_push_off_stops_it(env):
    factory, fake, push = env
    with factory() as db:
        db.add(
            UserNotificationPreference(
                owner_id=OWNER, event_type=EVENT_NEEDS_REVIEW, channel_type="push", target_id=None, is_enabled=False
            )
        )
        db.commit()
    assert attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, 1) is False
    push.assert_not_called()
    # A disabled push does not use up the window.
    assert not fake.keys


def test_unknown_owner_or_event_sends_nothing(env):
    _, _, push = env
    assert attention_push.notify_attention(None, EVENT_NEEDS_REVIEW, 1) is False
    assert attention_push.notify_attention(OWNER, "document.processed", 1) is False
    push.assert_not_called()


def test_new_review_item_has_no_id_but_an_existing_one_does(session_factory):
    with session_factory() as db:
        record = _file(db)
        meta = {"confidence_score": 5}
        first = enqueue_low_confidence_review(db, record, meta, 50)
        assert first is not None and first.id is None
        db.commit()
        second = enqueue_low_confidence_review(db, record, meta, 50)
        assert second is not None and second.id is not None


def test_failed_upload_step_fires_once_per_failure_and_pending_does_not(session_factory):
    from app.utils import logging as task_logging

    with session_factory() as db:
        file_id = _file(db).id
    with (
        patch.object(task_logging, "SessionLocal", session_factory),
        patch("app.utils.attention_push.notify_attention") as notify,
    ):
        task_logging.log_task_progress("t1", "upload_to_dropbox", "pending", "waiting", file_id=file_id)
        task_logging.log_task_progress("t1", "upload_to_dropbox", "in_progress", "go", file_id=file_id)
        task_logging.log_task_progress("t1", "convert_to_pdf", "failure", "x", file_id=file_id)
        notify.assert_not_called()
        task_logging.log_task_progress("t1", "upload_to_dropbox", "failure", "boom", file_id=file_id)
    notify.assert_called_once_with(OWNER, EVENT_DELIVERY_FAILED, file_id)


def _review_question(db, name="secret-invoice.pdf") -> tuple[int, int]:
    """A document with a pending review and its question; returns the document's and the question's id."""
    record = _file(db, name)
    record.document_title = "Rechnung Praxis Muster 120 EUR"
    db.add(DocumentReviewItem(file_id=record.id, reason="x", status="pending", created_by="system"))
    db.commit()
    return record.id, produce_pending_review(db, record).id


def test_push_names_the_question_but_not_the_document(env):
    factory, _, push = env
    with factory() as db:
        file_id, item_id = _review_question(db)
    attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, file_id)
    kwargs = push.call_args.kwargs
    assert kwargs["data"] == {
        "event_type": EVENT_NEEDS_REVIEW,
        "file_id": file_id,
        "list": "review",
        "item_id": item_id,
        "kind": "review",
        "url": f"/files/{file_id}",
    }
    for secret in ("Praxis", "120", "secret-invoice"):
        assert secret not in str(kwargs)


def test_the_only_new_question_brings_its_answers(env):
    factory, _, push = env
    with factory() as db:
        file_id, _ = _review_question(db)
    attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, file_id)
    assert push.call_args.kwargs["category_id"] == "attention_review"


def test_two_new_questions_bring_no_answers(env):
    factory, _, push = env
    with factory() as db:
        file_id, item_id = _review_question(db)
        other = _file(db, "b.pdf")
        produce_delivery(db, other.id, "upload_to_dropbox")
        db.commit()
    attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, file_id)
    assert push.call_args.kwargs["category_id"] is None
    assert push.call_args.kwargs["data"]["item_id"] == item_id


def test_an_old_question_brings_no_answers_and_other_people_do_not_count(env):
    factory, fake, push = env
    with factory() as db:
        file_id, item_id = _review_question(db)
        db.add(AttentionItem(kind="review", owner_id="other@example.com", question="q", options="[]", state="open"))
        db.commit()
    attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, file_id)
    assert push.call_args.kwargs["category_id"] == "attention_review"
    with factory() as db:
        db.get(AttentionItem, item_id).created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
        db.commit()
    fake.keys.clear()
    attention_push.notify_attention(OWNER, EVENT_NEEDS_REVIEW, file_id)
    assert push.call_args.kwargs["category_id"] is None


def test_category_reaches_expo():
    from app.utils.push_notification import send_expo_push_notification

    with patch("app.utils.push_notification.httpx.post") as post:
        post.return_value.json.return_value = {"data": []}
        send_expo_push_notification(["ExponentPushToken[x]"], "t", "b", category_id="attention_review")
        send_expo_push_notification(["ExponentPushToken[x]"], "t", "b")
    first, second = (call.kwargs["json"][0] for call in post.call_args_list)
    assert first["categoryId"] == "attention_review"
    assert "categoryId" not in second
