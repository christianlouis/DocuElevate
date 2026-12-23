"""Webhook events for questions, the scope ``questions:answer`` and answer links in the calendar (#1589)."""

import datetime as dt
import json
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AttentionAnswerLink, AttentionItem, AuditLog, DocumentFact, UserProfile
from app.utils import answer_links, calendar_answers, calendar_feed
from app.utils.agent_questions import QuestionBody, ask
from app.utils.attention_items import (
    answer_question,
    backfill,
    close_for_file,
    produce_delivery,
    produce_due_facts,
    produce_review,
    undo_answer,
)
from app.utils.log_masking import mask_feed_path
from app.utils.webhook import deliver_webhook, verify_signature
from tests.test_attention_items import SECRET, _all_kinds, _fact, _file, _review, db  # noqa: F401 - db is a fixture
from tests.test_token_scopes import bearer  # noqa: F401 - fixture

BASE = "http://localhost"


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "public_base_url", BASE)
    monkeypatch.setattr(settings, "session_secret", "0123456789abcdef0123456789abcdef")


@pytest.fixture
def sent():
    """Collect the events in the order they are sent."""
    events: list[tuple[str, dict]] = []
    with patch("app.utils.webhook.dispatch_webhook_event", side_effect=lambda name, data: events.append((name, data))):
        yield events


def _review_item(db: Session, **extra) -> AttentionItem:  # noqa: F811
    record = _file(db, **extra)
    item = produce_review(db, record, _review(db, record))
    db.commit()
    return item


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def test_created_and_answered_without_document_text(db: Session, sent) -> None:  # noqa: F811
    item = _review_item(db)
    answer_question(db, item.id, "ok", "christian", "app")
    (created, first), (answered, second) = sent
    assert (created, answered) == ("attention.created", "attention.answered")
    assert first == {
        "item_id": item.id,
        "kind": "review",
        "question": item.question,
        "options": [{"key": "ok", "label": "Looks right"}, {"key": "open_web", "label": "Fix in DocuElevate"}],
        "file_id": item.file_id,
        "due_at": None,
        "owner_id": "christian",
    }
    assert second == {**first, "answer_key": "ok", "answered_via": "app"}
    assert SECRET not in json.dumps(sent)


def test_only_committed_and_only_new_questions_are_sent(db: Session, sent) -> None:  # noqa: F811
    record = _file(db)
    produce_delivery(db, record.id, "upload_to_dropbox")
    assert sent == []  # nothing before the commit
    db.rollback()
    db.commit()
    assert sent == []  # rolled back, so it never happened
    for step in ("upload_to_dropbox", "upload_to_s3"):
        produce_delivery(db, record.id, step)
        db.commit()
    assert [name for name, _ in sent] == ["attention.created"]  # the second one refreshes the open question


def test_later_is_no_answer_and_undo_opens_again(db: Session, sent) -> None:  # noqa: F811
    item = _review_item(db)
    answer_question(db, item.id, "later_1d", "christian", "web")
    assert [name for name, _ in sent] == ["attention.created"]
    answer_question(db, item.id, "ok", "christian", "web")
    assert undo_answer(db, item, "christian")
    assert [name for name, _ in sent] == ["attention.created", "attention.answered", "attention.created"]


def test_settled_elsewhere_is_answered_and_obsolete_is_silent(db: Session, sent) -> None:  # noqa: F811
    first, second = _review_item(db), _review_item(db)
    sent.clear()
    close_for_file(db, "review", first.file_id, actor="christian", channel="web")
    close_for_file(db, "review", second.file_id, state="obsolete")
    db.commit()
    assert [(name, data["item_id"], data["answered_via"]) for name, data in sent] == [
        ("attention.answered", first.id, "web")
    ]


def test_private_documents_are_not_named(db: Session, sent) -> None:  # noqa: F811
    _review_item(db, is_private=True)
    _review_item(db, protection_level="D1")
    assert len(sent) == 2
    assert all("Stadtwerke" not in json.dumps(data) for _, data in sent)


def test_questions_of_assistants_send_events_once_and_keep_own_words_back(db: Session, sent) -> None:  # noqa: F811
    body = QuestionBody(key="k", question="Which year?", options=[{"label": "2025"}, {"label": "2026"}])
    for _ in range(2):
        item, _new = ask(db, "christian", "Claude", body, lambda _id: True)
    answer_question(db, item.id, "own_words", "christian", "web", "neither, ask my adviser")
    assert [name for name, _ in sent] == ["attention.created", "attention.answered"]
    assert "adviser" not in json.dumps(sent)


def test_backfill_of_old_questions_is_silent(db: Session, sent) -> None:  # noqa: F811
    _all_kinds(db)
    db.query(AttentionItem).delete()
    db.commit()
    sent.clear()
    assert backfill(db)["review"] == 1
    assert db.query(AttentionItem).count() == 4
    assert sent == []


def test_a_failing_webhook_never_stops_the_answer(db: Session) -> None:  # noqa: F811
    with patch("app.utils.webhook.dispatch_webhook_event", side_effect=RuntimeError("broker down")):
        item = _review_item(db)
        answer_question(db, item.id, "ok", "christian", "web")
    db.expire_all()
    assert item.state == "answered"


@pytest.mark.parametrize("event", ["attention.created", "attention.answered"])
def test_events_arrive_with_a_valid_signature(db: Session, monkeypatch, mocker, event) -> None:  # noqa: F811
    monkeypatch.setattr(settings, "webhook_enabled", True)
    mocker.patch("app.utils.webhook._resolve_public_address", return_value="203.0.113.10")
    post = mocker.patch("app.utils.webhook._send_pinned_post", return_value=(True, 204))
    delay = mocker.patch("app.tasks.webhook_tasks.deliver_webhook_task.delay")
    hook = {"id": 1, "url": "https://hooks.example.com/n8n", "secret": "s3cret", "events": [event]}
    mocker.patch("app.utils.webhook.get_active_webhooks_for_event", side_effect=lambda e: [hook] if e == event else [])
    item = _review_item(db)
    answer_question(db, item.id, "ok", "christian", "web")

    delay.assert_called_once()
    url, payload, secret = delay.call_args.args
    assert payload["event"] == event and payload["data"]["item_id"] == item.id
    assert deliver_webhook(url, payload, secret) is True
    body, headers = post.call_args.args[2:4]
    assert verify_signature(body, "s3cret", headers["X-Webhook-Signature"]) is True


# ---------------------------------------------------------------------------
# Scope questions:answer
# ---------------------------------------------------------------------------


@pytest.mark.security
def test_token_needs_the_scope_and_answers_for_its_owner_only(client: TestClient, db: Session, bearer) -> None:  # noqa: F811
    item = _review_item(db)
    url, body = f"/api/attention/items/{item.id}/answer", {"answer_key": "ok"}
    denied = client.post(url, json=body, headers=bearer(["read", "questions:write"], "christian"))
    assert denied.status_code == 403
    for stranger in ("julia", "mallory"):  # same Tribe, other Tribe
        assert client.post(url, json=body, headers=bearer(["questions:answer"], stranger)).status_code == 404
    mine = bearer(["questions:answer"], "christian")
    assert client.get("/api/files", headers=mine).status_code == 403
    assert client.post(url, json=body, headers=mine).status_code == 200
    db.expire_all()
    assert (item.state, item.answered_by, item.answered_via) == ("answered", "christian", "api")


@pytest.mark.security
def test_token_that_asks_cannot_answer_its_question(client: TestClient, db: Session, bearer) -> None:  # noqa: F811
    body = QuestionBody(key="k", question="Which year?", options=[{"label": "2025"}, {"label": "2026"}])
    item, _new = ask(db, "christian", "Claude", body, lambda _id: True)
    url = f"/api/attention/items/{item.id}/answer"
    both = bearer(["questions:write", "questions:answer"], "christian")
    assert client.post(url, json={"answer_key": "a1"}, headers=both).status_code == 403
    only = bearer(["questions:answer"], "christian")
    assert client.post(url, json={"answer_key": "a1"}, headers=only).status_code == 200


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------


def _ics(db: Session, owner: str = "christian") -> str:  # noqa: F811
    return calendar_feed.build_ics(db, owner, BASE).replace("\r\n ", "")


def _links(ics: str) -> list[str]:
    return re.findall(rf"{BASE}/a/([A-Za-z0-9_-]+)", ics)


def _post(client: TestClient, token: str, path: str = "", proof: str | None = None):
    data = {"answer_key": "done", "csrf_token": answer_links.csrf_proof(token) if proof is None else proof}
    return client.post(f"/a/{token}{path}", data=data)


def test_one_link_per_open_date_and_the_same_on_every_fetch(db: Session) -> None:  # noqa: F811
    record = _file(db)
    fact, bill = _fact(db, record), _fact(db, record, days=60)
    bill.kind = "payment_due"
    done = _fact(db, record)
    done.status = "done"
    db.commit()
    assert _links(_ics(db)) == []  # no subscription, no right to answer
    calendar_feed.issue_token(db, "christian")
    first, second = _ics(db), _ics(db)
    assert len(_links(first)) == 2 and _links(first) == _links(second)
    assert f"Done: {BASE}/a/c1-{fact.id}-" in first and f"Paid: {BASE}/a/c1-{bill.id}-" in first
    assert db.query(AttentionAnswerLink).count() == 0 and db.query(AttentionItem).count() == 0


def test_link_marks_the_date_done_after_a_click_and_can_be_undone(client: TestClient, db: Session, sent) -> None:  # noqa: F811
    fact = _fact(db, _file(db))
    produce_due_facts(db)
    calendar_feed.issue_token(db, "christian")
    (token,) = _links(_ics(db))
    page = client.get(f"/a/{token}")
    assert page.status_code == 200 and "Zahlung" in page.text
    assert "Stadtwerke" not in page.text and "later_1d" not in page.text
    assert _post(client, token, proof="wrong").status_code == 403
    db.expire_all()
    assert fact.status == "open"

    assert _post(client, token).status_code == 200
    db.expire_all()
    item = db.query(AttentionItem).one()
    assert (fact.status, item.state, item.answered_by, item.answered_via) == ("done", "answered", "christian", "link")
    assert [name for name, _ in sent] == ["attention.created", "attention.answered"]
    assert client.get(f"/a/{token}").status_code == 404 and _post(client, token).status_code == 404
    assert _links(_ics(db)) == []

    assert _post(client, token, "/undo").status_code == 200
    db.expire_all()
    assert fact.status == "open" and fact.resolved_at is None
    assert {row.action for row in db.query(AuditLog).all()} >= {"fact_done", "fact_reopened"}


@pytest.mark.security
def test_link_ends_with_the_subscription_and_cannot_be_forged(client: TestClient, db: Session) -> None:  # noqa: F811
    mine, theirs = _fact(db, _file(db)), _fact(db, _file(db, "julia"))
    calendar_feed.issue_token(db, "christian")
    (token,) = _links(_ics(db))
    other = token.replace(f"-{mine.id}-", f"-{theirs.id}-")
    for bad in (other, token[:-1] + ("0" if token[-1] != "0" else "1"), f"c999999999-1-{'0' * 64}"):
        assert client.get(f"/a/{bad}").status_code == 404 and _post(client, bad).status_code == 404
    # Even a genuine secret for a date of someone else opens nothing.
    feed = db.query(calendar_feed.CalendarFeedToken).one()
    foreign = calendar_answers.answer_url(feed, theirs, BASE).rsplit("/", 1)[1]
    assert client.get(f"/a/{foreign}").status_code == 404
    db.add(UserProfile(user_id="christian", is_blocked=True))
    db.commit()
    assert client.get(f"/a/{token}").status_code == 404
    db.query(UserProfile).delete()
    db.commit()
    assert client.get(f"/a/{token}").status_code == 200
    calendar_feed.issue_token(db, "christian")  # a renewed subscription
    assert client.get(f"/a/{token}").status_code == 404 and _post(client, token).status_code == 404
    assert {fact.status for fact in db.query(DocumentFact).all()} == {"open"}
    assert token not in mask_feed_path(f"/a/{token}")


def test_private_dates_are_not_named_and_undo_ends_after_a_day(client: TestClient, db: Session) -> None:  # noqa: F811
    fact = _fact(db, _file(db, is_private=True))
    calendar_feed.issue_token(db, "christian")
    (token,) = _links(_ics(db))
    assert "Zahlung" not in client.get(f"/a/{token}").text
    _post(client, token)
    db.expire_all()
    fact.resolved_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=25)
    db.commit()
    assert _post(client, token, "/undo").status_code == 404
