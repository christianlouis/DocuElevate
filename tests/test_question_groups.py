"""Many similar questions answered at once over the API (#1931): partial failure and the way back. Cards are never put together."""

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models import AttentionItem, DocumentReviewItem, DocumentSplitProposal, FileRecord
from app.utils import attention_items as ai
from app.utils import question_groups as groups
from tests.next_pages import make_letter, make_tribe, signed_in

CARDS = "/attention/cards"
ANSWER = "/api/attention/item-groups/answer"
UNDO = "/api/attention/item-groups/undo"


@pytest.fixture(autouse=True)
def accounts(monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")


def _review(db, title, owner="anna", sender: str | None = "Stadtwerke", date="2026-11-03", **fields) -> int:
    details = {"absender": sender, "date": date, "document_type": "Invoice"}
    letter = make_letter(db, owner, title, ai_metadata=json.dumps(details), protection_level="A", **fields)
    db.add(DocumentReviewItem(file_id=letter, reason="x", status="pending", created_by="system"))
    db.commit()
    return int(ai.produce_pending_review(db, db.get(FileRecord, letter)).id)


def _scan(db, title, sender="Stadtwerke") -> int:
    letter = make_letter(db, "anna", title, ai_metadata=json.dumps({"absender": sender}), protection_level="A")
    parts = [{"start_page": 0, "end_page": 1}, {"start_page": 2, "end_page": 4}]
    row = {"status": "needs_review", "detector_version": 1, "page_count": 5, "part_count": 2}
    db.add(DocumentSplitProposal(file_id=letter, parts=json.dumps({"parts": parts}), **row))
    item = ai.produce_split(db, letter)
    db.commit()
    return int(item.id)


def _states(db, ids) -> list[str]:
    db.expire_all()
    return [db.get(AttentionItem, i).state for i in ids]


def _reviews(db) -> list[str]:
    return [row.status for row in db.query(DocumentReviewItem).order_by(DocumentReviewItem.id)]


# -- answering and taking back -------------------------------------------------


def test_a_group_of_three_is_closed_and_opened_again(client, db_session):
    ids = [_review(db_session, title) for title in "abc"]
    with signed_in(client, "anna"):
        answer = client.post(ANSWER, json={"item_ids": ids, "answer_key": "ok"})
        assert answer.status_code == 200
        assert answer.json() == {"done": ids, "settled": [], "failed": [], "confirmation": "Questions answered: 3"}
        assert _states(db_session, ids) == ["answered"] * 3 and _reviews(db_session) == ["resolved"] * 3
        back = client.post(UNDO, json={"item_ids": ids}).json()
    assert back["done"] == ids and back["confirmation"] == "Questions open again: 3"
    assert _states(db_session, ids) == ["open"] * 3 and _reviews(db_session) == ["pending"] * 3


def test_a_group_can_be_put_off_and_fetched_back(client, db_session):
    ids = [_review(db_session, title) for title in "ab"]
    with signed_in(client, "anna"):
        client.post(ANSWER, json={"item_ids": ids, "answer_key": "later_7d"})
        assert ai.visible_items(db_session, "anna") == []
        assert client.post(UNDO, json={"item_ids": ids}).json()["done"] == ids
    db_session.expire_all()
    assert len(ai.visible_items(db_session, "anna")) == 2


def test_a_partly_failed_group_names_what_stays_open(client, db_session, monkeypatch):
    good, bad, settled = (_review(db_session, title) for title in ("Good", "Bad", "Settled"))
    ai.answer_question(db_session, settled, "ok", "anna", "web")
    real = ai._ACTIONS[ai.KIND_REVIEW]

    def action(db, item, *rest):
        if item.id == bad:
            item.answer_text = "half done"
            raise RuntimeError("database went away")
        return real(db, item, *rest)

    monkeypatch.setitem(ai._ACTIONS, ai.KIND_REVIEW, action)
    with signed_in(client, "anna"):
        result = client.post(ANSWER, json={"item_ids": [bad, settled, good], "answer_key": "ok"}).json()
    assert (result["done"], result["settled"]) == ([good], [settled])
    assert result["failed"] == [{"id": bad, "title": "Bad"}]
    assert _states(db_session, [good, bad]) == ["answered", "open"]
    assert db_session.get(AttentionItem, bad).answer_text is None


def test_answers_that_cannot_be_taken_back_are_refused(client, db_session):
    letter = make_letter(db_session, "anna", "Letter")
    item = int(ai.produce_delivery(db_session, letter, "upload_to_dropbox").id)
    db_session.commit()
    review = _review(db_session, "a")
    with signed_in(client, "anna"):
        result = client.post(ANSWER, json={"item_ids": [item], "answer_key": "retry"}).json()
        assert result["failed"] == [{"id": item, "title": "Letter"}] and result["done"] == []
        assert client.post(ANSWER, json={"item_ids": [review], "answer_key": "open_web"}).status_code == 422
        assert client.post(ANSWER, json={"item_ids": [], "answer_key": "ok"}).status_code == 422
        too_many = list(range(1, groups.MAX_GROUP + 2))
        assert client.post(ANSWER, json={"item_ids": too_many, "answer_key": "ok"}).status_code == 422
    assert _states(db_session, [item, review]) == ["open", "open"]


@pytest.mark.security
def test_nobody_else_sees_answers_or_reopens_the_group(client, db_session):
    """Neither a member of the same Tribe nor the admin of another one, and they learn nothing about it."""
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "montag", {"mia": "Mia"}, admin="mia")
    ids = [_review(db_session, f"SECRET-{n}", tribe_id="sonntag") for n in range(2)]
    hidden = [{"id": i, "title": ""} for i in ids]
    for other in ("ben", "mia"):
        with signed_in(client, other):
            assert "SECRET" not in client.get(CARDS).text
            assert client.post(ANSWER, json={"item_ids": ids, "answer_key": "ok"}).json()["failed"] == hidden
    assert _states(db_session, ids) == ["open"] * 2
    for i in ids:
        ai.answer_question(db_session, i, "ok", "anna", "web")
    for other in ("ben", "mia"):
        with signed_in(client, other):
            assert client.post(UNDO, json={"item_ids": ids}).json()["failed"] == hidden
    assert _states(db_session, ids) == ["answered"] * 2


# -- the page ------------------------------------------------------------------


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_every_document_has_its_own_card(client, db_session, interface):
    """Details, stacks and due dates of one sender are never put together: each is decided by looking at it."""
    ids = [
        _review(db_session, "<b>First</b>"),
        _review(db_session, "Second"),
        _scan(db_session, "A"),
        _scan(db_session, "B"),
    ]
    with signed_in(client, "anna", interface=interface):
        html = client.get(CARDS).text
    assert sorted(int(number) for number in re.findall(r'data-item="(\d+)"', html)) == sorted(ids)
    assert "4 questions left in this round" in html
    assert "&lt;b&gt;First&lt;/b&gt;" in html and "<b>First</b>" not in html


def test_the_newest_letter_comes_first_however_often_a_question_came_back(client, db_session):
    now = datetime.now(timezone.utc)
    newest, oldest, middle = (_review(db_session, f"Letter {i}", sender=f"Sender {i}") for i in range(3))
    for item_id, days in ((newest, 0), (oldest, 13), (middle, 7)):
        item = db_session.get(AttentionItem, item_id)
        db_session.get(FileRecord, item.file_id).created_at = now - timedelta(days=days)
        item.resurface_count = int(item_id == oldest)
    db_session.commit()
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
    assert sorted((newest, middle, oldest), key=lambda i: html.index(f'data-item="{i}"')) == [newest, middle, oldest]
