"""Questions of assistants, their answers and the acting tools of the MCP server (#1560, #1563). Invented data."""

import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from app.api.api_tokens import generate_api_token, hash_token
from app.models import (
    ApiToken,
    AttentionItem,
    DocumentFact,
    DocumentReviewItem,
    FileRecord,
    McpOAuthGrant,
    TaxItem,
    UserContextProfile,
)
from app.services import mcp_tools
from app.services.mcp_oauth import EXTRAS
from app.utils import attention_items as ai
from tests.test_mcp_remote import (
    MEMBER,
    OWNER,
    STRANGER,
    call,
    consent_value,
    decide,
    documents,  # noqa: F401 - fixture
    enabled,  # noqa: F401 - fixture
    ids,
    register,
    sign_in,
    start,
    token_request,
)

ALL = tuple(EXTRAS)
SCOPES = (
    "read read_fulltext read_sensitive tax:read tax:write questions:write tasks:write profile:read profile:write "
    "payments:read letters:write letters:send"
)
OPTIONS = [
    {"label": "Yes, for work", "tax": {"purpose": "business", "share_percent": 50}},
    {"label": "No, private", "tax": {"counts": False}},
]


@pytest.fixture(autouse=True)
def data(documents, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_sidecar_refresh", lambda *a, **k: 0)
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_context_mirror", lambda *a, **k: 0)
    monkeypatch.setattr("app.api.tax_items.queue_sidecar_refresh", lambda *a, **k: 0)


def connect(client, db, user=OWNER, access="full", extra=ALL, scope=SCOPES):
    client_id = register(client).json()["client_id"]
    sign_in(client, db, user)
    response = decide(client, consent_value(start(client, client_id, scope=scope)), access=access, extra=list(extra))
    assert response.status_code == 303, response.text
    code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
    client.cookies.clear()
    return token_request(client, client_id, code).json()


def answer(client, db, item_id, user=OWNER, **body):
    """Answer like the web page does."""
    sign_in(client, db, user)
    response = client.post(f"/api/attention/items/{item_id}/answer", json=body, headers={"X-CSRF-Token": "csrf"})
    client.cookies.clear()
    return response


def api_token(db, *scopes, owner=OWNER):
    plain = generate_api_token()
    db.add(
        ApiToken(
            owner_id=owner,
            name="Tax script",
            token_hash=hash_token(plain),
            token_prefix=plain[:12],
            scopes=json.dumps(scopes),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
    )
    db.commit()
    return {"Authorization": f"Bearer {plain}"}


# -- ask and answer ------------------------------------------------------------


def test_question_is_asked_once_and_answered(client, db_session):
    tokens = connect(client, db_session)
    question = {
        "key": "gap-2026-11-12",
        "question": "Is there a receipt for this?",
        "options": [{"label": "I will upload it"}, {"label": "There is none"}],
        "document_ids": [1],
        "amount_cents": 4700,
        "date": "2026-11-12",
        "person": "Alex",
    }
    first = call(client, tokens, "ask_user", **question)
    assert first["created"] and first["state"] == "open"
    again = call(client, tokens, "ask_user", **question)
    assert not again["created"] and again["question_id"] == first["question_id"]

    sign_in(client, db_session, OWNER)
    page = client.get("/attention/questions").text
    for text in ("Claude asks", "Is there a receipt for this?", "47.00 EUR", "Alex", "Document 1"):
        assert text in page
    assert client.get("/api/attention/summary").json()["questions"] == 1
    assert "/attention/cards?kind=agent_question" in client.get("/").text

    done = answer(client, db_session, first["question_id"], answer_key="a2", text="Lost it")
    assert done.status_code == 200, done.text
    assert answer(client, db_session, first["question_id"], answer_key="a1").status_code == 409
    result = call(client, tokens, "list_answers", keys=["gap-2026-11-12"])["questions"][0]
    assert (result["state"], result["answer"], result["answer_text"]) == ("answered", "There is none", "Lost it")
    assert call(client, tokens, "ask_user", **question)["answer"] == "There is none"
    assert call(client, tokens, "list_answers", state="open")["total"] == 0


def test_own_words_and_dismiss(client, db_session):
    tokens = connect(client, db_session)
    two = [{"label": "A"}, {"label": "B"}]
    asked = [call(client, tokens, "ask_user", key=k, question="Which?", options=two)["question_id"] for k in "xy"]
    assert answer(client, db_session, asked[0], answer_key="own_words").status_code == 422
    assert answer(client, db_session, asked[0], answer_key="own_words", text="Neither").status_code == 200
    assert answer(client, db_session, asked[1], answer_key="dismiss").status_code == 200
    found = {q["key"]: q for q in call(client, tokens, "list_answers")["questions"]}
    assert found["x"]["answer"] is None and found["x"]["answer_text"] == "Neither"
    assert found["y"]["state"] == "dismissed"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"document_ids": [4]}, "Document 4 not found"),
        ({"document_ids": [5]}, "Document 5 not found"),
        ({"options": [{"label": "Same"}, {"label": " same "}]}, "must differ"),
        ({"options": OPTIONS}, "tax_item_id"),
        ({"tax_item_id": 99}, "Tax entry not found"),
        ({"options": [{"label": "A", "recommended": True}, {"label": "B"}]}, "reason"),
        ({"reason": "Because"}, "reason"),
        (
            {"options": [{"label": "A", "recommended": True}, {"label": "B", "recommended": True}], "reason": "Both"},
            "one",
        ),
    ],
)
def test_bad_questions_are_refused(client, db_session, change, problem):
    tokens = connect(client, db_session)
    question = {"key": "k", "question": "Q?", "options": [{"label": "A"}, {"label": "B"}]} | change
    assert problem in call(client, tokens, "ask_user", **question)
    assert db_session.query(AttentionItem).count() == 0


def test_too_many_open_questions(client, db_session, monkeypatch):
    monkeypatch.setattr("app.utils.agent_questions.MAX_OPEN", 1)
    tokens = connect(client, db_session)
    two = [{"label": "A"}, {"label": "B"}]
    assert call(client, tokens, "ask_user", key="1", question="Q?", options=two)["created"]
    assert "waiting" in call(client, tokens, "ask_user", key="2", question="Q?", options=two)


@pytest.mark.security
@pytest.mark.parametrize("other", [MEMBER, STRANGER])
def test_questions_belong_to_one_person(client, db_session, other):
    """Neither a member of the same Tribe nor someone from another Tribe sees or answers them."""
    mine, theirs = connect(client, db_session), connect(client, db_session, other)
    two = [{"label": "A"}, {"label": "B"}]
    asked = call(client, mine, "ask_user", key="k", question="PRIVATE-QUESTION", options=two)
    assert call(client, theirs, "list_answers")["total"] == 0
    assert call(client, theirs, "ask_user", key="k", question="Mine", options=two)["created"]
    assert answer(client, db_session, asked["question_id"], user=other, answer_key="a1").status_code == 404
    sign_in(client, db_session, other)
    assert "PRIVATE-QUESTION" not in client.get("/attention/questions").text


def test_question_text_is_escaped(client, db_session):
    tokens = connect(client, db_session)
    options = [{"label": "<img src=x>"}, {"label": "B"}]
    call(client, tokens, "ask_user", key="k", question="<script>alert(1)</script>", options=options)
    sign_in(client, db_session, OWNER)
    page = client.get("/attention/questions").text
    assert "<script>alert(1)" not in page and "<img src=x>" not in page


# -- answers about tax entries -------------------------------------------------


@pytest.mark.parametrize(
    ("key", "text", "expected"),
    [
        ("a1", None, ("confirmed", "business", 50, "Yes, for work")),
        ("a1", "Trade fair", ("confirmed", "business", 50, "Trade fair")),
        ("a2", None, ("rejected", None, 100, "No, private")),
        ("own_words", "Half of it", ("suggested", None, 100, "Half of it")),
        ("dismiss", None, ("suggested", None, 100, None)),
    ],
)
def test_answer_is_stored_on_the_tax_entry(client, db_session, key, text, expected):
    tokens = connect(client, db_session)
    entry = call(client, tokens, "list_tax_items")["items"][0]["tax_item_id"]
    asked = call(client, tokens, "ask_user", key="k", question="For work?", options=OPTIONS, tax_item_id=entry)
    assert asked["document_ids"] == [1]
    sign_in(client, db_session, OWNER)
    page = client.get("/attention/questions").text
    assert "Confirms the tax entry" in page and "Marks the tax entry as not relevant" in page
    assert answer(client, db_session, asked["question_id"], answer_key=key, text=text).status_code == 200
    db_session.expire_all()
    item = db_session.get(TaxItem, entry)
    assert (item.status, item.purpose, item.share_percent, item.reason) == expected


@pytest.mark.security
def test_no_token_answers_a_question_about_a_tax_entry(client, db_session):
    """The assistant that asks must not be able to confirm the entry itself."""
    tokens = connect(client, db_session)
    asked = call(client, tokens, "ask_user", key="k", question="Q?", options=OPTIONS, tax_item_id=1)
    assert "not found" in call(client, tokens, "answer_task", task_id=asked["question_id"], option="a1")
    assert call(client, tokens, "list_tasks")["total"] == 0
    url = f"/api/attention/items/{asked['question_id']}/answer"
    assert client.post(url, json={"answer_key": "a1"}, headers=api_token(db_session, "*")).status_code == 404
    limited = api_token(db_session, "read", "questions:write", "tax:write")
    assert client.post(url, json={"answer_key": "a1"}, headers=limited).status_code == 403
    db_session.expire_all()
    assert db_session.get(TaxItem, 1).status == "suggested"
    assert db_session.get(AttentionItem, asked["question_id"]).state == "open"


# -- REST ----------------------------------------------------------------------


def test_rest_asks_and_reads(client, db_session):
    headers = api_token(db_session, "read", "questions:write")
    body = {"key": "k", "question": "Q?", "options": [{"label": "A"}, {"label": "B"}], "document_ids": [1]}
    first = client.post("/api/agent-questions", json=body, headers=headers)
    assert first.status_code == 201, first.text
    assert client.post("/api/agent-questions", json=body, headers=headers).status_code == 200
    assert db_session.query(AttentionItem).one().agent_name == "Tax script"
    listed = client.get("/api/agent-questions?key=k&state=open", headers=headers).json()
    assert listed["total"] == 1 and listed["questions"][0]["question"] == "Q?"
    assert (
        client.post("/api/agent-questions", json=body | {"key": "2", "document_ids": [4]}, headers=headers).status_code
        == 422
    )


@pytest.mark.security
def test_rest_needs_the_scope(client, db_session):
    headers = api_token(db_session, "read", "tax:write")
    assert client.get("/api/agent-questions", headers=headers).status_code == 403
    others = api_token(db_session, "questions:write", owner=MEMBER)
    ours = api_token(db_session, "questions:write")
    body = {"key": "k", "question": "Q?", "options": [{"label": "A"}, {"label": "B"}]}
    assert client.post("/api/agent-questions", json=body, headers=ours).status_code == 201
    assert client.get("/api/agent-questions", headers=others).json()["total"] == 0


# -- permissions ---------------------------------------------------------------


@pytest.mark.security
def test_nothing_acts_without_its_check_box(client, db_session):
    tokens = connect(client, db_session, extra=())
    two = [{"label": "A"}, {"label": "B"}]
    refused = {
        "ask_user": {"key": "k", "question": "Q?", "options": two},
        "list_answers": {},
        "answer_task": {"task_id": 1, "option": "ok"},
        "mark_deadline_done": {"deadline_id": 1},
        "suggest_tax_entry": {"document_id": 1, "category": "travel", "year": 2025},
        "get_context_profile": {},
        "update_context_profile": {"employer": "ACME"},
    }
    for tool, arguments in refused.items():
        assert "The user did not allow" in call(client, tokens, tool, **arguments), tool
    grant = db_session.query(McpOAuthGrant).one()
    assert json.loads(grant.scopes) == ["read", "read_fulltext", "tax:read"]


@pytest.mark.security
def test_check_boxes_need_a_request_for_them(client, db_session):
    """An assistant that asked for reading only never gets more, whatever the form says."""
    connect(client, db_session, scope="read read_fulltext")
    assert json.loads(db_session.query(McpOAuthGrant).one().scopes) == ["read", "read_fulltext"]


def test_consent_page_offers_boxes_unticked(client, db_session):
    client_id = register(client).json()["client_id"]
    sign_in(client, db_session, OWNER)
    page = client.get(start(client, client_id, scope=SCOPES)).text
    assert page.count('type="checkbox"') == len(EXTRAS) and "checked>" not in page
    page = client.get(start(client, client_id)).text
    assert 'type="checkbox"' not in page


# -- tasks and deadlines -------------------------------------------------------


def _review(db, file_id):
    record = db.get(FileRecord, file_id)
    review = DocumentReviewItem(file_id=file_id, status="pending", reason="low_confidence")
    db.add(review)
    db.flush()
    item = ai.produce_review(db, record, review)
    db.commit()
    return item.id


def test_tasks_are_listed_and_done(client, db_session):
    task, foreign = _review(db_session, 1), _review(db_session, 3)
    tokens = connect(client, db_session)
    listed = call(client, tokens, "list_tasks")
    assert [t["task_id"] for t in listed["tasks"]] == [task]
    assert [o["key"] for o in listed["tasks"][0]["options"]] == ["ok", "later_1d", "later_3d", "later_7d"]
    assert "not found" in call(client, tokens, "answer_task", task_id=foreign, option="ok")
    assert "not found" in call(client, tokens, "answer_task", task_id=task, option="open_web")
    assert call(client, tokens, "answer_task", task_id=task, option="ok")["state"] == "answered"
    assert "already" in call(client, tokens, "answer_task", task_id=task, option="ok")
    db_session.expire_all()
    assert db_session.get(AttentionItem, task).answered_via == "mcp"


@pytest.mark.security
def test_level_e_has_no_tasks_or_deadlines(client, db_session):
    task = _review(db_session, 1)
    db_session.add(DocumentFact(file_id=1, owner_id=OWNER, kind="deadline", label="L", due_date=date(2027, 1, 5)))
    db_session.get(FileRecord, 1).protection_level = "E"
    db_session.commit()
    fact = db_session.query(DocumentFact.id).scalar()
    tokens = connect(client, db_session, access="sensitive")
    assert call(client, tokens, "list_tasks")["total"] == 0
    assert call(client, tokens, "list_upcoming")["deadlines"] == []
    assert "not found" in call(client, tokens, "answer_task", task_id=task, option="ok")
    assert "not found" in call(client, tokens, "mark_deadline_done", deadline_id=fact)


def test_deadlines_hide_what_a_withheld_document_says(client, db_session):
    db_session.get(FileRecord, 2).protection_level = "D2"
    for file_id in (1, 2, 3):
        db_session.add(
            DocumentFact(
                file_id=file_id,
                owner_id=OWNER if file_id < 3 else MEMBER,
                kind="payment_due",
                label=f"LABEL-{file_id}",
                payee=f"PAYEE-{file_id}",
                due_date=date(2027, 1, file_id),
            )
        )
    db_session.commit()
    for fact in db_session.query(DocumentFact).filter(DocumentFact.file_id < 3):
        ai.produce_fact_due(db_session, fact, db_session.get(FileRecord, fact.file_id))
    db_session.commit()
    tokens = connect(client, db_session)
    listed = call(client, tokens, "list_upcoming")
    assert listed["deadlines"][0]["label"] == "LABEL-1"
    text = json.dumps(listed) + json.dumps(call(client, tokens, "list_tasks"))
    assert "LABEL-2" not in text and "PAYEE-2" not in text and "LABEL-3" not in text
    first = listed["deadlines"][0]["deadline_id"]
    assert call(client, tokens, "mark_deadline_done", deadline_id=first)["status"] == "done"
    assert call(client, tokens, "list_upcoming")["total"] == 1
    assert call(client, tokens, "list_tasks")["total"] == 1
    foreign = db_session.query(DocumentFact.id).filter(DocumentFact.file_id == 3).scalar()
    assert "not found" in call(client, tokens, "mark_deadline_done", deadline_id=foreign)


# -- tax entries and profile ---------------------------------------------------


def test_tax_entries_are_only_suggested(client, db_session):
    tokens = connect(client, db_session)
    entry = call(client, tokens, "suggest_tax_entry", document_id=2, category="travel", year=2025, reason="Fair")
    assert entry["status"] == "suggested"
    changed = call(
        client, tokens, "suggest_tax_entry",
        document_id=2, category="travel", year=2025, tax_item_id=entry["tax_item_id"], share_percent=30,
    )  # fmt: skip
    assert changed["share_percent"] == 30 and changed["tax_item_id"] == entry["tax_item_id"]
    item = db_session.get(TaxItem, entry["tax_item_id"])
    assert item.source == "agent"
    item.status = "confirmed"
    db_session.commit()
    refused = call(
        client, tokens, "suggest_tax_entry",
        document_id=2, category="travel", year=2025, tax_item_id=entry["tax_item_id"], share_percent=100,
    )  # fmt: skip
    assert "The user has decided" in refused
    for file_id in (3, 4, 5):
        assert "not found" in call(
            client, tokens, "suggest_tax_entry", document_id=file_id, category="travel", year=2025
        )


def test_profile_without_the_calendar(client, db_session):
    from app.utils.encryption import encrypt_value

    db_session.add(UserContextProfile(owner_id=OWNER, calendar_ics_url=encrypt_value("https://cal.example/SECRET")))
    db_session.commit()
    tokens = connect(client, db_session)
    saved = call(
        client, tokens, "update_context_profile",
        employer="ACME", objects=[{"name": "Flat 1", "address": "Example Street 1", "kind": "rental"}],
    )  # fmt: skip
    read = call(client, tokens, "get_context_profile")
    assert read == saved and read["employer"] == "ACME" and "SECRET" not in json.dumps(read)
    assert "Invalid" in call(client, tokens, "update_context_profile", objects=[{"name": "x", "kind": "castle"}])
    other = connect(client, db_session, MEMBER)
    assert call(client, other, "get_context_profile")["employer"] is None


# -- more ways to search -------------------------------------------------------


def test_filters_for_tax_entries_and_amounts(client, db_session):
    record = db_session.get(FileRecord, 2)
    record.ai_metadata = json.dumps({"filename": "2026-02-01_Notice", "monetary_amounts": ["1.234,56 EUR"]})
    db_session.commit()
    tokens = connect(client, db_session)
    assert ids(call(client, tokens, "find_documents", tax_year=2025)) == {1}
    assert ids(call(client, tokens, "find_documents", tax_year=2024)) == set()
    assert ids(call(client, tokens, "find_documents", tax_category="rental")) == {1}
    assert ids(call(client, tokens, "find_documents", tax_purpose="business")) == set()
    assert ids(call(client, tokens, "find_documents", min_amount=1000, max_amount=1300)) == {2}
    without = connect(client, db_session, scope="read")
    assert "did not allow" in call(client, without, "find_documents", tax_year=2025)


@pytest.mark.parametrize(
    ("text", "number"),
    [("1.234,56 EUR", 1234.56), ("1,234.56", 1234.56), ("47", 47), ("EUR 12,5", 12.5), ("1.234", 1234), ("x", None),
     ("-3,20 €", -3.2), ("1'000.00 CHF", 1000)],
)  # fmt: skip
def test_amounts_are_read_in_both_notations(text, number):
    assert mcp_tools._number(text) == number


def test_similar_documents_need_readable_contents(client, db_session, monkeypatch):
    seen = {}

    def similar(db, file_id, *, limit, threshold, accessible_file_ids):
        seen["ids"] = set(accessible_file_ids)
        return [{"file_id": 1, "similarity_score": 0.9}]

    monkeypatch.setattr("app.utils.similarity.find_similar_documents", similar)
    db_session.get(FileRecord, 2).protection_level = "D2"
    db_session.commit()
    tokens = connect(client, db_session)
    result = call(client, tokens, "similar_documents", document_id=3)
    assert ids(result) == {1} and result["documents"][0]["similarity"] == 0.9
    assert seen["ids"] == {1, 3}
    assert "sensitive" in call(client, tokens, "similar_documents", document_id=2)
    assert "not found" in call(client, tokens, "similar_documents", document_id=4)
