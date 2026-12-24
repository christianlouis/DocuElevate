"""The answer "Split is right" splits the scan after a moment in which it can be taken back."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import AttentionItem, FileRecord
from app.tasks.split_on_ingest import split_incoming_document
from app.utils import answer_links
from app.utils import attention_items as ai
from app.utils.split_edit import load_data
from tests.next_pages import signed_in
from tests.test_split_edit import _row, scan, worker  # noqa: F401 - fixtures

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def accounts(monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)


@pytest.fixture
def queue():
    with patch.object(split_incoming_document, "apply_async") as queued:
        yield queued


@pytest.fixture
def question(db_session, scan):  # noqa: F811
    item = ai.produce_split(db_session, scan.id)
    db_session.commit()
    return int(item.id)


def _token(db_session, scan) -> str:  # noqa: F811
    return load_data(_row(db_session, scan))["ingest"]["token"]


def _time_is_up(db_session, scan) -> None:  # noqa: F811
    """Let the time to take the answer back be over."""
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    row = _row(db_session, scan)
    data = load_data(row)
    data["ingest"]["hold_until"] = past
    row.parts = json.dumps(data)
    for item in db_session.query(AttentionItem):
        item.context = json.dumps({**ai.context_of(item), "split_at": past})
    db_session.commit()


def test_the_answer_splits_the_scan_after_a_minute(client, db_session, scan, question, queue, worker):  # noqa: F811
    with signed_in(client, "alice"):
        answer = client.post(f"/api/attention/items/{question}/answer", json={"answer_key": "correct"})
    assert answer.status_code == 200
    assert "split into 3 letters in a minute" in answer.json()["confirmation"]
    token = _token(db_session, scan)
    queue.assert_called_once_with(args=(scan.id,), kwargs={"token": token}, countdown=60)
    row = _row(db_session, scan)
    assert (row.status, row.review, row.reviewed_by) == ("applying", "correct", "alice")

    queue.reset_mock()
    assert split_incoming_document.run(scan.id, token=token)["status"] == "waiting"  # a clock that is behind
    assert 0 < queue.call_args.kwargs["countdown"] <= 60
    worker.assert_not_called()

    _time_is_up(db_session, scan)
    assert split_incoming_document.run(scan.id, token=token)["status"] == "applied"
    assert [call.kwargs["split_parent_id"] for call in worker.call_args_list] == [scan.id] * 3
    assert ai.undo_answer(db_session, db_session.get(AttentionItem, question), "alice") is False
    assert _row(db_session, scan).status == "applied"


def test_a_taken_back_answer_splits_nothing(client, db_session, scan, question, queue, worker):  # noqa: F811
    before = _row(db_session, scan).parts
    group = {"item_ids": [question]}
    with signed_in(client, "alice"):
        answer = client.post("/api/attention/item-groups/answer", json={**group, "answer_key": "correct"}).json()
        assert answer["done"] == [question] and 0 < answer["undo_seconds"] < 60
        assert "Scans split in a minute: 1" in answer["confirmation"]
        first = _token(db_session, scan)
        assert client.post("/api/attention/item-groups/undo", json=group).json()["done"] == [question]
    row = _row(db_session, scan)
    assert (row.status, row.review, json.loads(row.parts)) == ("needs_review", None, json.loads(before))
    assert db_session.get(AttentionItem, question).state == "open"

    # The task that is still queued must neither split the scan nor check it like a new one, also after a new answer.
    assert split_incoming_document.run(scan.id, token=first)["status"] == "outdated"
    ai.answer_question(db_session, question, "correct", "alice", "web")
    _time_is_up(db_session, scan)
    assert split_incoming_document.run(scan.id, token=first)["status"] == "outdated"
    worker.assert_not_called()


def test_when_the_time_is_up_the_answer_stays(client, db_session, scan, question, queue):  # noqa: F811
    ai.answer_question(db_session, question, "correct", "alice", "web")
    _time_is_up(db_session, scan)
    item = db_session.get(AttentionItem, question)
    assert ai.is_reversible(item) is False
    with signed_in(client, "alice"):
        result = client.post("/api/attention/item-groups/undo", json={"item_ids": [question]}).json()
    assert result["done"] == [] and [entry["id"] for entry in result["failed"]] == [question]
    assert _row(db_session, scan).status == "applying"


def test_a_scan_that_cannot_be_split_is_asked_about_again(db_session, scan, question, queue, worker, tmp_path):  # noqa: F811
    ai.answer_question(db_session, question, "correct", "alice", "app")
    token = _token(db_session, scan)
    _time_is_up(db_session, scan)
    (tmp_path / "stack.pdf").write_bytes(b"%PDF-broken")
    assert split_incoming_document.run(scan.id, token=token)["status"] == "failed"
    db_session.expire_all()
    again = db_session.query(AttentionItem).filter_by(kind="split", state="open").one()
    assert again.id != question
    worker.assert_not_called()


@pytest.mark.parametrize(("key", "channel"), [("wrong", "web"), ("correct", "mcp")])
def test_other_answers_and_assistants_only_leave_a_note(db_session, scan, question, queue, key, channel):  # noqa: F811
    ai.answer_question(db_session, question, key, "alice", channel)
    row = _row(db_session, scan)
    assert (row.status, row.review) == ("needs_review", key)
    queue.assert_not_called()


def test_nobody_else_can_split_the_scan(client, db_session, scan, question, queue):  # noqa: F811
    with signed_in(client, "bob"):
        url = f"/api/attention/items/{question}/answer"
        assert client.post(url, json={"answer_key": "correct"}).status_code == 404
    db_session.get(FileRecord, scan.id).owner_id = "bob"  # handed on after the question was asked
    db_session.commit()
    with pytest.raises(ai.NotAllowed):
        ai.answer_question(db_session, question, "correct", "alice", "web")
    db_session.rollback()
    assert _row(db_session, scan).status == "needs_review"
    queue.assert_not_called()


def test_the_link_in_a_mail_says_what_happens(client, db_session, question, queue):
    item = db_session.get(AttentionItem, question)
    token = answer_links.issue_answer_link(db_session, item, "alice").rsplit("/", 1)[1]
    db_session.commit()
    assert "split into its letters a minute later" in client.get(f"/a/{token}").text
    form = {"answer_key": "correct", "csrf_token": answer_links.csrf_proof(token)}
    done = client.post(f"/a/{token}", data=form).text
    assert "The scan is split in a minute" in done and "24 hours" not in done
    client.post(f"/a/{token}/undo", data=form)
    db_session.expire_all()
    assert db_session.get(AttentionItem, question).state == "open"
