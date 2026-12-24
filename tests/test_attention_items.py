"""One question model for "Needs you" (#1585): producers, answer checks, actions and sync with old paths."""

import datetime as dt
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AttentionItem,
    DocumentFact,
    DocumentReviewItem,
    DocumentSplitProposal,
    FileRecord,
    Tenant,
    Tribe,
    TribeMembership,
)
from app.utils import attention_items as ai
from app.utils.attention_items import (
    AlreadyAnswered,
    InvalidOption,
    NotAllowed,
    answer_question,
    backfill,
    produce_assign,
    produce_delivery,
    produce_due_facts,
    produce_review,
    produce_split,
)
from app.utils.fact_reminders import instance_now

TRIBE = "family"
SECRET = "GEHEIMER OCR TEXT 4711"


@pytest.fixture
def db(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add(Tribe(id=TRIBE, tenant_id="default", name="Familie Krakau"))
    db_session.add(Tribe(id="other", tenant_id="default", name="Andere"))
    db_session.flush()
    for user, role in (("christian", "admin"), ("julia", "member"), ("emma", "member")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=user, role=role))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="other", user_id="mallory", role="admin"))
    db_session.commit()
    return db_session


def _file(db: Session, owner: str = "christian", **extra) -> FileRecord:
    record = FileRecord(
        filehash=f"h{db.query(FileRecord).count()}",
        original_filename="scan.pdf",
        local_filename="scan.pdf",
        ocr_text=SECRET,
        file_size=10,
        owner_id=owner,
        tenant_id="default",
        **{"tribe_id": TRIBE, "document_title": "Rechnung Stadtwerke", **extra},
    )
    db.add(record)
    db.commit()
    return record


def _review(db: Session, record: FileRecord) -> DocumentReviewItem:
    item = DocumentReviewItem(file_id=record.id, reason="low", status="pending", created_by="system")
    db.add(item)
    db.commit()
    return item


def _split(db: Session, record: FileRecord) -> DocumentSplitProposal:
    row = DocumentSplitProposal(file_id=record.id, status="needs_review", detector_version=1, part_count=2)
    db.add(row)
    db.commit()
    return row


def _fact(db: Session, record: FileRecord, days: int = 3) -> DocumentFact:
    fact = DocumentFact(
        file_id=record.id,
        owner_id=record.owner_id,
        kind="deadline",
        label="Zahlung",
        due_date=instance_now().date() + dt.timedelta(days=days),
        status="open",
    )
    db.add(fact)
    db.commit()
    return fact


def _inbox(db: Session) -> FileRecord:
    return _file(db, tribe_intake=True, assignment_pending=True, is_private=True)


def _open(db: Session, kind: str) -> list[AttentionItem]:
    return db.query(AttentionItem).filter(AttentionItem.kind == kind, AttentionItem.state == "open").all()


def _all_kinds(db: Session) -> dict[str, FileRecord]:
    """One open source of each of the five producer kinds, each item produced twice."""
    files = {kind: _file(db) for kind in ("review", "split", "delivery", "fact_due")}
    files["assign_person"] = _inbox(db)
    review = _review(db, files["review"])
    _split(db, files["split"])
    fact = _fact(db, files["fact_due"])
    for _ in range(2):
        produce_review(db, files["review"], review)
        produce_split(db, files["split"].id)
        produce_assign(db, files["assign_person"])
        produce_delivery(db, files["delivery"].id, "upload_to_dropbox")
        ai.produce_fact_due(db, fact, files["fact_due"])
        db.commit()
    produce_due_facts(db)
    return files


# ---------------------------------------------------------------------------
# Producers
# ---------------------------------------------------------------------------


def test_each_producer_keeps_one_open_item(db: Session) -> None:
    files = _all_kinds(db)
    for kind, record in files.items():
        items = _open(db, kind)
        assert len(items) == 1, kind
        assert items[0].file_id == record.id
        assert items[0].agent_may_answer is True
        assert 2 <= len(ai.options_of(items[0])) <= 4


def test_questions_hold_no_document_text(db: Session) -> None:
    _all_kinds(db)
    for item in db.query(AttentionItem).all():
        assert SECRET not in item.question
        assert SECRET not in (item.options or "")
        assert SECRET not in (item.context or "")
        assert len(item.question) <= 300


def test_delivery_item_collects_failed_steps(db: Session) -> None:
    record = _file(db)
    produce_delivery(db, record.id, "upload_to_dropbox")
    produce_delivery(db, record.id, "upload_to_s3")
    db.commit()
    (item,) = _open(db, "delivery")
    assert ai.context_of(item)["steps"] == ["upload_to_dropbox", "upload_to_s3"]


def test_backfill_is_idempotent(db: Session) -> None:
    record = _file(db)
    _review(db, record)
    _split(db, _file(db))
    _inbox(db)
    _fact(db, _file(db))
    first = backfill(db)
    second = backfill(db)
    assert first == second
    assert first["review"] == first["split"] == first["assign_person"] == first["fact_due"] == 1
    assert db.query(AttentionItem).count() == 4


def test_split_proposal_store_opens_and_closes_the_question(db: Session) -> None:
    from app.tasks.document_split import store_proposal

    record = _file(db)
    store_proposal(db, record.id, {"status": "needs_review", "parts": "{}"})
    db.commit()
    assert len(_open(db, "split")) == 1
    store_proposal(db, record.id, {"status": "single", "parts": "{}"})
    db.commit()
    assert _open(db, "split") == []


def test_assign_producer_offers_the_suggestion_first(db: Session) -> None:
    record = _inbox(db)
    with patch("app.utils.learned_identifiers.suggest", return_value="emma"):
        item = produce_assign(db, record)
    assert ai.context_of(item)["candidates"][0] == "emma"
    assert ai.options_of(item)[-1]["key"] == "open_web"


# ---------------------------------------------------------------------------
# answer_question checks
# ---------------------------------------------------------------------------


def test_wrong_owner_is_refused(db: Session) -> None:
    record = _file(db)
    item = produce_review(db, record, _review(db, record))
    db.commit()
    with pytest.raises(NotAllowed):
        answer_question(db, item.id, "ok", "julia", "web")


def test_admin_of_another_tribe_is_refused(db: Session) -> None:
    item = produce_assign(db, _inbox(db))
    db.commit()
    with pytest.raises(NotAllowed):
        answer_question(db, item.id, "person_1", "mallory", "web")
    with pytest.raises(NotAllowed):
        answer_question(db, item.id, "person_1", "julia", "web")  # member, not admin


def test_invalid_option_is_refused(db: Session) -> None:
    record = _file(db)
    item = produce_review(db, record, _review(db, record))
    db.commit()
    with pytest.raises(InvalidOption):
        answer_question(db, item.id, "retry", "christian", "web")


def test_second_answer_is_refused(db: Session) -> None:
    record = _file(db)
    item = produce_review(db, record, _review(db, record))
    db.commit()
    answer_question(db, item.id, "ok", "christian", "app")
    with pytest.raises(AlreadyAnswered):
        answer_question(db, item.id, "ok", "christian", "app")


def test_agents_need_permission(db: Session) -> None:
    record = _file(db)
    item = produce_review(db, record, _review(db, record))
    item.agent_may_answer = False
    db.commit()
    with pytest.raises(NotAllowed):
        answer_question(db, item.id, "ok", "christian", "mcp")
    answer_question(db, item.id, "ok", "christian", "web")


def test_open_web_changes_nothing(db: Session) -> None:
    record = _file(db)
    review = _review(db, record)
    item = produce_review(db, record, review)
    db.commit()
    _, result = answer_question(db, item.id, "open_web", "christian", "mail")
    assert result["url"] == f"/files/{record.id}"
    db.refresh(review)
    db.refresh(item)
    assert (review.status, item.state) == ("pending", "open")


# ---------------------------------------------------------------------------
# Actions match the old web paths
# ---------------------------------------------------------------------------


def test_review_ok_resolves_like_the_old_path(db: Session) -> None:
    record = _file(db)
    review = _review(db, record)
    item = produce_review(db, record, review)
    db.commit()
    answer_question(db, item.id, "ok", "christian", "app")
    db.refresh(review)
    assert (review.status, review.resolved_by) == ("resolved", "christian")
    assert (item.state, item.answered_via, item.answer_key) == ("answered", "app", "ok")


def test_split_verdict_is_written(db: Session) -> None:
    record = _file(db)
    row = _split(db, record)
    item = produce_split(db, record.id)
    db.commit()
    answer_question(db, item.id, "wrong", "christian", "chat")
    db.refresh(row)
    assert (row.review, row.reviewed_by) == ("wrong", "christian")


def test_assign_gives_the_document_away(db: Session) -> None:
    record = _inbox(db)
    item = produce_assign(db, record)
    db.commit()
    key = next(o["key"] for i, o in enumerate(ai.options_of(item)) if ai.context_of(item)["candidates"][i] == "julia")
    with patch("app.api.tribe_inbox._deliver_now", return_value=0):
        answer_question(db, item.id, key, "christian", "link")
    db.refresh(record)
    assert (record.owner_id, record.assignment_pending) == ("julia", False)
    db.refresh(item)
    assert (item.state, item.answered_via) == ("answered", "link")


def test_delivery_retry_queues_the_failed_steps(db: Session) -> None:
    record = _file(db)
    item = produce_delivery(db, record.id, "upload_to_dropbox")
    db.commit()
    with patch("app.api.files._queue_upload_retry", return_value={"status": "queued"}) as retry:
        _, result = answer_question(db, item.id, "retry", "christian", "web")
    assert retry.call_args.args[1] == "upload_to_dropbox"
    assert result["queued"] == ["upload_to_dropbox"]


def test_fact_done_and_snooze(db: Session) -> None:
    record = _file(db)
    fact = _fact(db, record)
    item = ai.produce_fact_due(db, fact, record)
    db.commit()
    answer_question(db, item.id, "remind_3d", "christian", "app")
    db.refresh(item)
    assert item.state == "open" and item.snooze_until is not None
    assert ai.visible_items(db, "christian") == []
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=4)
    assert [i.id for i in ai.visible_items(db, "christian", now=later)] == [item.id]
    answer_question(db, item.id, "done", "christian", "app")
    db.refresh(fact)
    assert fact.status == "done"


# ---------------------------------------------------------------------------
# API and sync with the old web paths
# ---------------------------------------------------------------------------


@pytest.fixture
def as_christian(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "christian"})
    monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: "christian")


def test_api_lists_and_answers(client: TestClient, db: Session, as_christian) -> None:
    record = _file(db)
    review = _review(db, record)
    item = produce_review(db, record, review)
    assign = produce_assign(db, _inbox(db))
    other = _file(db, owner="emma", tribe_id="other")
    produce_review(db, other, _review(db, other))
    db.commit()
    listed = client.get("/api/attention/items").json()
    assert {i["id"] for i in listed["items"]} == {item.id, assign.id}
    assert client.post(f"/api/attention/items/{item.id}/answer", json={"answer_key": "bad"}).status_code == 422
    answered = client.post(f"/api/attention/items/{item.id}/answer", json={"answer_key": "ok"})
    assert answered.status_code == 200
    assert answered.json()["item"]["answered_via"] == "web"
    assert client.post(f"/api/attention/items/{item.id}/answer", json={"answer_key": "ok"}).status_code == 409


def test_api_hides_other_peoples_items(client: TestClient, db: Session, as_christian) -> None:
    record = _file(db, owner="emma")
    item = produce_review(db, record, _review(db, record))
    db.commit()
    assert client.post(f"/api/attention/items/{item.id}/answer", json={"answer_key": "ok"}).status_code == 404


def test_old_review_path_closes_the_item(client: TestClient, db: Session, as_christian) -> None:
    record = _file(db)
    review = _review(db, record)
    item = produce_review(db, record, review)
    db.commit()
    response = client.post(f"/api/review-queue/{review.id}/resolve", json={"status": "resolved"})
    assert response.status_code == 200, response.text
    db.refresh(item)
    assert (item.state, item.answered_via) == ("answered", "web")


def test_old_inbox_path_closes_the_item(client: TestClient, db: Session, as_christian) -> None:
    record = _inbox(db)
    item = produce_assign(db, record)
    db.commit()
    with patch("app.api.tribe_inbox._deliver_now", return_value=0):
        response = client.post(f"/api/tribes/{TRIBE}/inbox/{record.id}/assign", json={"user_ids": ["emma"]})
    assert response.status_code == 200
    db.refresh(item)
    assert item.state == "answered"


def test_old_fact_path_closes_the_item(client: TestClient, db: Session, as_christian) -> None:
    record = _file(db)
    fact = _fact(db, record)
    item = ai.produce_fact_due(db, fact, record)
    db.commit()
    assert client.patch(f"/api/facts/{fact.id}", json={"status": "done"}).status_code == 200
    db.refresh(item)
    assert item.state == "answered"


def test_old_split_path_closes_the_item(client: TestClient, db: Session, as_christian) -> None:
    record = _file(db)
    _split(db, record)
    item = produce_split(db, record.id)
    db.commit()
    response = client.post(f"/api/document-splits/{record.id}/review", json={"review": "correct"})
    assert response.status_code == 200, response.text
    db.refresh(item)
    assert item.state == "answered"


def test_translations_exist() -> None:
    import json
    from pathlib import Path

    en = json.loads(Path("frontend/translations/en.json").read_text())
    for key in ("review", "split", "assign_person", "delivery", "fact_due"):
        assert f"attention_items.question.{key}" in en
