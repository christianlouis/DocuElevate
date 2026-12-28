"""The conversation in the app: order, language, pictures and what an answer did (#1588)."""

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import AttentionItem, DocumentReviewItem, FileRecord, UserIntegration
from app.utils import attention_items as ai
from app.utils.attention_feed import confirmation, push_category

ME = "christian"


@pytest.fixture(autouse=True)
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": ME})
    monkeypatch.setattr("app.config.settings.multi_user_enabled", True)


@pytest.fixture
def db(db_session: Session) -> Session:
    return db_session


def _file(db: Session, name: str, owner: str = ME, **values) -> FileRecord:
    values = {"document_title": f"Titel {name}", "protection_level": "A", **values}
    record = FileRecord(
        filehash=name, original_filename=name, local_filename=name, file_size=1, owner_id=owner, **values
    )
    db.add(record)
    db.commit()
    return record


def _review(db: Session, name: str, **values) -> AttentionItem:
    record = _file(db, name, **values)
    db.add(DocumentReviewItem(file_id=record.id, reason="x", status="pending", created_by="system"))
    db.commit()
    item = ai.produce_pending_review(db, record)
    assert item is not None
    return item


def _get(client: TestClient, query: str = "", language: str = "de") -> dict:
    response = client.get(f"/api/attention/items{query}", headers={"Accept-Language": language})
    assert response.status_code == 200, response.text
    return response.json()


def test_oldest_question_first_and_the_tapped_one_before_all(client: TestClient, db: Session) -> None:
    ids = [_review(db, f"{n}.pdf").id for n in range(3)]
    assert [i["id"] for i in _get(client, "?order=oldest")["items"]] == ids
    assert [i["id"] for i in _get(client, f"?order=oldest&first={ids[2]}")["items"]] == [ids[2], ids[0], ids[1]]
    page = _get(client, "?order=oldest&limit=1")
    assert page["total"] == 3 and [i["id"] for i in page["items"]] == ids[:1]


def test_a_question_of_someone_else_cannot_be_put_first(client: TestClient, db: Session) -> None:
    mine, other = _review(db, "a.pdf"), _review(db, "b.pdf", owner="emma")
    listed = _get(client, f"?order=oldest&first={other.id}")
    assert [i["id"] for i in listed["items"]] == [mine.id]


def test_question_and_answers_are_in_the_readers_language(client: TestClient, db: Session) -> None:
    _review(db, "a.pdf")
    german, english = _get(client)["items"][0], _get(client, language="en")["items"][0]
    assert german["question"] == "Stimmen die Angaben zu „Titel a.pdf“?"
    assert english["question"] != german["question"]
    assert (german["options"][0]["key"], german["options"][0]["label"]) == ("ok", "Passt")
    assert german["options"][0]["consequence"].startswith("Die Angaben gelten als geprüft.")


def test_a_signed_in_person_sees_a_picture_of_every_document_they_may_open(client: TestClient, db: Session) -> None:
    mine = [_review(db, "a.pdf"), _review(db, "b.pdf", is_private=True), _review(db, "c.pdf", protection_level="D1")]
    _review(db, "d.pdf", owner="emma", is_private=True)
    shown = {i["id"]: (i["thumbnail"], i["document"]) for i in _get(client)["items"]}
    assert shown == {item.id: (True, f"Titel {name}.pdf") for item, name in zip(mine, "abc", strict=True)}


def test_trashed_documents_ask_nothing(client: TestClient, db: Session) -> None:
    item = _review(db, "a.pdf")
    db.get(FileRecord, item.file_id).deleted_at = dt.datetime.now(dt.timezone.utc)
    db.commit()
    assert _get(client)["total"] == 0


def test_summary_counts_questions_no_other_number_contains(client: TestClient, db: Session) -> None:
    _review(db, "a.pdf")
    ai.produce_split(db, _file(db, "b.pdf").id)
    db.commit()
    counts = client.get("/api/attention/summary").json()
    assert counts["other"] == 1


def test_answer_says_what_happened(client: TestClient, db: Session) -> None:
    item = _review(db, "a.pdf")
    url, german = f"/api/attention/items/{item.id}/answer", {"Accept-Language": "de"}
    opened = client.post(url, json={"answer_key": "open_web"}, headers=german).json()
    assert opened["confirmation"] is None
    done = client.post(url, json={"answer_key": "ok"}, headers=german).json()
    assert done["confirmation"] == "Erledigt, die Angaben sind bestätigt."


@pytest.mark.parametrize(
    ("scopes", "client_header", "channel"),
    [(None, "app", "web"), (["*"], None, "api"), (["*"], "app", "app"), (["app"], None, "app")],
)
def test_channel_of_an_answer(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch, scopes, client_header, channel
) -> None:
    monkeypatch.setattr("app.utils.token_scopes.request_token_scopes", lambda request: scopes)
    item = _review(db, "a.pdf")
    headers = {"X-DocuElevate-Client": client_header} if client_header else {}
    answered = client.post(f"/api/attention/items/{item.id}/answer", json={"answer_key": "ok"}, headers=headers)
    assert answered.json()["item"]["answered_via"] == channel


def test_retry_names_the_destination(db: Session) -> None:
    own = UserIntegration(owner_id=ME, name="Mein Archiv", integration_type="DROPBOX", direction="DESTINATION")
    theirs = UserIntegration(owner_id="emma", name="Geheim", integration_type="DROPBOX", direction="DESTINATION")
    db.add_all([own, theirs])
    record = _file(db, "a.pdf")
    item = ai.produce_delivery(db, record.id, "upload_to_dropbox")
    db.commit()
    assert item is not None

    def say(*steps: str) -> str | None:
        return confirmation(db, item, "retry", {"queued": list(steps)}, "de")

    assert say("upload_to_dropbox") == "Erledigt, wird noch einmal gesendet an: Dropbox."
    assert "Dropbox, Mein Archiv" in (say("upload_to_dropbox", f"upload_to_user_integration_{own.id}") or "")
    assert "Geheim" not in (say(f"upload_to_user_integration_{theirs.id}") or "")
    assert "ging nicht" in (say() or "")


def test_other_confirmations(db: Session) -> None:
    fact = AttentionItem(kind="fact_due", owner_id=ME, question="q", options="[]")
    assert confirmation(db, fact, "done", {}, "de") == "Erledigt, ist abgehakt."
    assert "3 Tagen" in (confirmation(db, fact, "remind_3d", {"snooze_until": "x"}, "de") or "")
    assert "morgen" in (confirmation(db, fact, "later_1d", {}, "de") or "")
    options = '[{"key": "person_1", "label": "Julia"}]'
    assign = AttentionItem(kind="assign_person", owner_id=ME, question="q", options=options)
    assert confirmation(db, assign, "person_1", {}, "de") == "Erledigt, das Dokument geht an Julia."
    agent = AttentionItem(kind="agent_question", owner_id=ME, question="q", options="[]")
    assert confirmation(db, agent, "dismiss", {}, "de") != confirmation(db, agent, "yes", {}, "de")


def test_only_kinds_with_fixed_answers_have_buttons_on_the_notification(db_session) -> None:
    with_buttons = {kind for kind in ai.KINDS if push_category(db_session, AttentionItem(kind=kind, file_id=1))}
    assert with_buttons == {"review", "split", "delivery", "fact_due"}
