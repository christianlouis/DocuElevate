"""Letters written and posted by assistants over MCP. LetterXpress is a stand-in, all people are invented."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from PIL import Image

from app.config import settings
from app.models import (
    AttentionItem,
    FileRecord,
    LetterAccount,
    LetterAddress,
    LetterDraft,
    SentLetter,
)
from app.services import letter_requests, letterxpress, reply_drafts
from app.utils import attention_items as ai
from app.utils.answer_links import issue_answer_link
from app.utils.attention_digest import _question_block
from app.utils.attention_feed import feed_entry
from app.utils.encryption import encrypt_value
from tests.test_agent_questions import answer, connect
from tests.test_letters import Service
from tests.test_mcp_remote import (
    MEMBER,
    OWNER,
    STRANGER,
    call,
    consent_value,
    documents,  # noqa: F401 - fixture
    enabled,  # noqa: F401 - fixture
    register,
    rpc,
    sign_in,
    start,
)

pytestmark = pytest.mark.integration

SCOPES = "read read_fulltext letters:write letters:send"
WRITE, SEND = ("letters",), ("letters_send",)
TO = {"name": "Stadtwerke", "street": "Hauptstr. 5", "zip": "10115", "city": "Berlin"}
SENDER = {"name": "Karla Beispiel", "street": "Lindenweg 4", "zip": "50667", "city": "Köln"}
TEXT = {"recipient": TO, "subject": "Zählerstand", "body": "Guten Tag,\n\nder Zähler steht auf 4711."}


@pytest.fixture(autouse=True)
def service(documents, monkeypatch, tmp_path):  # noqa: F811
    fake = Service()
    monkeypatch.setattr(letterxpress.requests, "request", fake.request)
    monkeypatch.setattr(
        "pdf2image.convert_from_bytes", lambda *_args, **_options: [Image.new("RGB", (661, 935), "white")]
    )
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    with (
        patch("app.utils.ai_provider.get_ai_provider", side_effect=AssertionError("no AI")),
        patch("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay"),
        patch("app.services.mcp_letters.dispatch_user_notification") as told,
    ):
        fake.told = told
        yield fake


def _account(db, owner=OWNER, live=True) -> None:
    db.add(
        LetterAccount(
            owner_id=owner,
            provider="letterxpress",
            credentials_encrypted=encrypt_value(json.dumps({"username": "u", "apikey": "k"})),
            live=live,
            **{f"sender_{key}": value for key, value in SENDER.items()},
        )
    )
    db.commit()


def _news(service) -> list[str]:
    return [one.args[1] for one in service.told.call_args_list]


def _write(client, tokens, **values) -> dict:
    letter = call(client, tokens, "write_letter", **{**TEXT, **values})
    assert isinstance(letter, dict), letter
    return letter


# -- permissions ---------------------------------------------------------------


def test_the_boxes_say_what_they_allow_and_are_not_ticked(client, db_session):
    client_id = register(client).json()["client_id"]
    sign_in(client, db_session, OWNER)
    value = consent_value(start(client, client_id, scope=SCOPES))
    page = client.get("/oauth/consent", params={"request": value}).text
    assert 'value="letters"' in page and 'value="letters_send"' in page and " checked" not in page
    assert "without asking me" in page and "LetterXpress credit" in page and "10 letters a day" in page


def test_without_the_box_no_tool_works(client, db_session, service):
    _account(db_session)
    tokens = connect(client, db_session, extra=(), scope=SCOPES)
    for tool, arguments in {
        "list_letter_senders": {},
        "find_letter_addresses": {"query": "Stadt"},
        "write_letter": TEXT,
        "get_letter": {"letter_id": 1},
        "list_letters": {},
        "request_letter_sending": {"letter_id": 1},
        "send_letter": {"letter_id": 1},
        "cancel_letter": {"letter_id": 1},
    }.items():
        assert "did not allow" in call(client, tokens, tool, **arguments), tool
    assert db_session.query(LetterDraft).count() == 0 and service.calls == []


def test_writing_does_not_allow_sending(client, db_session, service):
    _account(db_session)
    tokens = connect(client, db_session, extra=WRITE, scope=SCOPES)
    letter = _write(client, tokens)
    assert "without asking" in call(client, tokens, "send_letter", letter_id=letter["letter_id"])
    assert "without asking" in call(client, tokens, "cancel_letter", letter_id=letter["letter_id"])
    assert service.uploads() == [] and db_session.query(SentLetter).count() == 0


@pytest.mark.parametrize("other", [MEMBER, STRANGER])
def test_nobody_else_reaches_the_letter(client, db_session, service, other):
    for owner in (OWNER, other):
        _account(db_session, owner)
    letter = _write(client, connect(client, db_session, extra=SEND, scope=SCOPES))["letter_id"]
    tokens = connect(client, db_session, user=other, extra=WRITE + SEND, scope=SCOPES)
    for tool in ("get_letter", "request_letter_sending", "send_letter", "cancel_letter"):
        assert "not found" in call(client, tokens, tool, letter_id=letter), tool
    assert "not found" in call(client, tokens, "write_letter", letter_id=letter, subject="Mine")
    assert call(client, tokens, "list_letters")["total"] == 0
    # Documents of others are neither answered nor enclosed.
    assert "not found" in call(client, tokens, "write_letter", kind="reply", document_id=2)
    assert "not found" in call(client, tokens, "write_letter", **TEXT, enclosure_ids=[2])
    assert service.uploads() == []


def test_letters_of_the_user_stay_theirs(client, db_session):
    draft = reply_drafts.create_letter(db_session, OWNER)
    db_session.commit()
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    assert "not found" in call(client, tokens, "get_letter", letter_id=draft.id)
    assert "not found" in call(client, tokens, "send_letter", letter_id=draft.id)
    assert _write(client, tokens)["letter_id"] != draft.id


def test_tools_announce_that_they_cost_money(client, db_session):
    tokens = connect(client, db_session, extra=(), scope=SCOPES)
    tools = rpc(client, tokens["access_token"], "tools/list").json()["result"]["tools"]
    hints = {one["name"]: one["annotations"] for one in tools}
    for name in ("send_letter", "cancel_letter"):
        assert hints[name]["destructiveHint"] and hints[name]["openWorldHint"] and not hints[name]["readOnlyHint"]
    assert not hints["write_letter"]["destructiveHint"] and hints["get_letter"]["readOnlyHint"]


# -- writing -------------------------------------------------------------------


def test_a_letter_is_written_and_changed(client, db_session, service):
    _account(db_session)
    tokens = connect(client, db_session, extra=WRITE, scope=SCOPES)
    first = call(client, tokens, "write_letter", subject="Zählerstand")
    assert first["state"] == "draft" and "body" in first["missing"] and "recipient" in " ".join(first["missing"])
    whole = _write(client, tokens, letter_id=first["letter_id"])
    assert whole["missing"] == [] and "4711" in whole["text"] and "Karla Beispiel" in whole["text"]
    assert whole["page"].endswith(f"/reply-drafts/{first['letter_id']}")
    assert call(client, tokens, "list_letters")["letters"][0]["subject"] == "Zählerstand"
    senders = call(client, tokens, "list_letter_senders")
    assert senders["letter_service_connected"] and senders["live"]
    # What an assistant writes does not become a known address by itself.
    assert db_session.query(LetterAddress).count() == 0 and service.uploads() == []


def test_bad_input_is_explained(client, db_session):
    tokens = connect(client, db_session, extra=WRITE, scope=SCOPES)
    assert "Invalid letter" in call(client, tokens, "write_letter", recipient={"planet": "Mars"})
    assert "document_id" in call(client, tokens, "write_letter", kind="reply")
    assert "document_id" in call(client, tokens, "write_letter", document_id=1)


def test_a_known_address_is_found(client, db_session):
    tokens = connect(client, db_session, extra=WRITE, scope=SCOPES)
    from app.services import address_book

    address_book.keep(db_session, OWNER, {**TO, "extra": "", "country": ""})
    address_book.keep(db_session, STRANGER, {**TO, "name": "Stadtwerke Fremd", "extra": "", "country": ""})
    db_session.commit()
    (found,) = call(client, tokens, "find_letter_addresses", query="Stadtw")["addresses"]
    assert (found["name"], found["zip"], found["source"]) == ("Stadtwerke", "10115", "person")


# -- sending without a question ------------------------------------------------


def test_a_letter_goes_out_as_registered_letter_once(client, db_session, service):
    _account(db_session)
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    number = _write(client, tokens)["letter_id"]
    sent = call(client, tokens, "send_letter", letter_id=number)
    assert sent["state"] == "accepted" and sent["sent"]["charged_cents"] == 90 and not sent["sent"]["test"]
    (upload,) = service.uploads()
    assert upload["registered"] == "r1" and service.calls[-1][2]["auth"]["mode"] == "live"
    assert _news(service) == ["letter.assistant_sent"]
    record = db_session.query(FileRecord).filter_by(owner_id=OWNER, document_title=sent["subject"]).one_or_none()
    draft = db_session.get(LetterDraft, number)
    record = record or db_session.get(FileRecord, draft.filed_file_id)
    assert record.is_private and record.owner_id == OWNER

    assert "went out already" in call(client, tokens, "send_letter", letter_id=number)
    assert "stays as it is" in call(client, tokens, "write_letter", letter_id=number, body="Other")
    assert len(service.uploads()) == 1
    assert "sending_since" not in reply_drafts.content_of(db_session.get(LetterDraft, number))
    taken_back = call(client, tokens, "cancel_letter", letter_id=number)
    assert taken_back["state"] == "cancelled"
    # Whoever took it back had a reason, so the same letter does not go out again.
    assert "taken back" in call(client, tokens, "send_letter", letter_id=number) and len(service.uploads()) == 1


def test_a_letter_to_another_address_is_stopped(client, db_session, service):
    _account(db_session)
    service.address = "Somebody\nOther Street 1\n20095 Hamburg"
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    sent = call(client, tokens, "send_letter", letter_id=_write(client, tokens)["letter_id"])
    assert sent["state"] == "cancelled" and sent["sent"]["problem"] and _news(service) == []


@pytest.mark.parametrize(("registered", "code"), [("hand", "r2"), ("no", None)])
def test_other_ways_to_send(client, db_session, service, registered, code):
    _account(db_session)
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    call(client, tokens, "send_letter", letter_id=_write(client, tokens)["letter_id"], registered=registered)
    assert service.uploads()[0].get("registered") == code


def test_a_lost_answer_is_never_sent_again(client, db_session, service):
    _account(db_session)
    service.lose_answer, service.keep_lost = True, False
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    number = _write(client, tokens)["letter_id"]
    assert call(client, tokens, "send_letter", letter_id=number)["state"] == "unclear"
    assert "went out already" in call(client, tokens, "send_letter", letter_id=number)
    assert len(service.uploads()) == 1


def test_a_refused_letter_may_be_tried_again(client, db_session, service):
    _account(db_session)
    service.refuse = True
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    number = _write(client, tokens)["letter_id"]
    assert isinstance(call(client, tokens, "send_letter", letter_id=number), str)
    assert _news(service) == []
    assert call(client, tokens, "get_letter", letter_id=number)["state"] == "failed"
    service.refuse = False
    assert call(client, tokens, "send_letter", letter_id=number)["state"] == "accepted"
    assert db_session.query(LetterDraft).filter(LetterDraft.filed_at.isnot(None)).count() == 1


def test_two_calls_at_the_same_time_send_one_letter(client, db_session, service):
    _account(db_session)
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    number = _write(client, tokens)["letter_id"]
    draft = db_session.get(LetterDraft, number)
    letter_requests._claim(db_session, draft)
    assert "being sent right now" in call(client, tokens, "send_letter", letter_id=number)
    assert "being sent right now" in call(client, tokens, "write_letter", letter_id=number, body="Other")
    assert service.uploads() == []
    # A server that stopped in between does not block the letter for ever.
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    letter_requests._put(db_session, draft, sending_since=old)
    db_session.commit()
    assert call(client, tokens, "send_letter", letter_id=number)["state"] == "accepted"


def test_a_day_has_a_limit(client, db_session, service, monkeypatch):
    monkeypatch.setattr(letter_requests, "MAX_SENT_A_DAY", 2)
    _account(db_session)
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    numbers = [_write(client, tokens, subject=f"Brief {n}")["letter_id"] for n in range(3)]
    results = [call(client, tokens, "send_letter", letter_id=number) for number in numbers]
    assert [isinstance(one, dict) for one in results] == [True, True, False] and "At most 2" in results[2]
    assert len(service.uploads()) == 2
    # The letter that has to wait is still a draft and can be submitted.
    assert call(client, tokens, "request_letter_sending", letter_id=numbers[2])["state"] == "waiting_for_approval"
    db_session.query(SentLetter).update({"confirmed_at": datetime.now(timezone.utc) - timedelta(days=2)})
    db_session.commit()
    assert call(client, tokens, "send_letter", letter_id=numbers[2])["state"] == "accepted"


def test_what_cannot_be_sent_is_refused_before_it_is_filed(client, db_session, service):
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    unconnected = _write(client, tokens, sender_id=None)["letter_id"]
    assert isinstance(call(client, tokens, "send_letter", letter_id=unconnected), str)
    _account(db_session)
    empty = call(client, tokens, "write_letter", subject="Only this")["letter_id"]
    assert "not complete" in call(client, tokens, "send_letter", letter_id=empty)
    abroad = _write(client, tokens, recipient={**TO, "country": "Österreich"})["letter_id"]
    assert "within Germany" in call(client, tokens, "send_letter", letter_id=abroad)
    assert (
        service.uploads() == [] and db_session.query(LetterDraft).filter(LetterDraft.filed_at.isnot(None)).count() == 0
    )


def test_a_test_letter_can_be_sent_for_real_later(client, db_session, service):
    _account(db_session, live=False)
    tokens = connect(client, db_session, extra=SEND, scope=SCOPES)
    number = _write(client, tokens)["letter_id"]
    tried = call(client, tokens, "send_letter", letter_id=number)
    assert tried["sent"]["test"] and service.calls[-1][2]["auth"]["mode"] == "test"
    db_session.query(LetterAccount).update({"live": True})
    db_session.commit()
    real = call(client, tokens, "send_letter", letter_id=number)
    assert real["state"] == "accepted" and not real["sent"]["test"]


# -- asking the user -----------------------------------------------------------


def test_the_user_is_asked_and_refuses(client, db_session, service):
    _account(db_session)
    tokens = connect(client, db_session, extra=WRITE + SEND, scope=SCOPES)
    number = _write(client, tokens)["letter_id"]
    asked = call(client, tokens, "request_letter_sending", letter_id=number)
    assert asked["state"] == "waiting_for_approval" and asked["request"]["price_cents"] == 90
    assert service.uploads() == [] and _news(service) == ["letter.approval"]
    assert "waits for the user" in call(client, tokens, "write_letter", letter_id=number, body="Other")
    assert "waits for the user" in call(client, tokens, "request_letter_sending", letter_id=number)

    item = db_session.query(AttentionItem).filter_by(kind=ai.KIND_LETTER).one()
    entry = feed_entry(db_session, item, "en")
    assert "Stadtwerke" in entry["question"] and entry["recommended"] is None
    assert "0.90 EUR" in entry["background"] and "Registered letter" in entry["background"]
    assert any("Zählerstand" in line for line in entry["lines"]) and any("10115 Berlin" in li for li in entry["lines"])
    sign_in(client, db_session, OWNER)
    page = client.get(f"/reply-drafts/{number}").text
    assert "wants to have it sent" in page
    assert client.get("/attention/cards?kind=letter").status_code == 200
    client.cookies.clear()

    for other in (MEMBER, STRANGER):
        assert answer(client, db_session, item.id, user=other, answer_key="letter_refuse").status_code in (403, 404)
    assert answer(client, db_session, item.id, answer_key="letter_refuse").status_code == 200
    assert call(client, tokens, "get_letter", letter_id=number)["state"] == "refused"
    # A no holds, also for an assistant that may send by itself, until the letter is another one.
    assert "refused" in call(client, tokens, "send_letter", letter_id=number) and service.uploads() == []
    assert _write(client, tokens, letter_id=number, body="Shorter.")["state"] == "draft"


def test_the_user_sends_it(client, db_session, service):
    _account(db_session)
    tokens = connect(client, db_session, extra=WRITE, scope=SCOPES)
    number = _write(client, tokens)["letter_id"]
    call(client, tokens, "request_letter_sending", letter_id=number, registered="hand", color=True)
    sign_in(client, db_session, OWNER)
    headers = {"X-CSRF-Token": "csrf"}
    file_id = client.post(f"/api/reply-drafts/{number}/file", headers=headers).json()["file_id"]
    form = client.get(f"/files/{file_id}/letter").text
    assert "&#34;registered&#34;: &#34;hand&#34;" in form or "&quot;registered&quot;: &quot;hand&quot;" in form
    body = {"recipient": TO, "registered": "hand", "color": True, "duplex": True, "cover": False}
    ready = client.post(f"/api/files/{file_id}/letters", json=body, headers=headers).json()
    assert client.post(f"/api/letters/{ready['id']}/send", headers=headers).status_code == 200
    client.cookies.clear()
    assert db_session.query(AttentionItem).filter_by(kind=ai.KIND_LETTER).one().state == ai.STATE_ANSWERED
    done = call(client, tokens, "get_letter", letter_id=number)
    assert done["state"] == "accepted" and done["sent"]["registered"] == "hand"


def test_a_discarded_letter_asks_no_more(client, db_session):
    _account(db_session)
    tokens = connect(client, db_session, extra=WRITE, scope=SCOPES)
    number = _write(client, tokens)["letter_id"]
    call(client, tokens, "request_letter_sending", letter_id=number)
    sign_in(client, db_session, OWNER)
    assert client.delete(f"/api/reply-drafts/{number}", headers={"X-CSRF-Token": "csrf"}).status_code < 300
    assert db_session.query(AttentionItem).filter_by(kind=ai.KIND_LETTER).one().state == ai.STATE_OBSOLETE


def test_mails_and_links_name_nobody(client, db_session):
    _account(db_session)
    tokens = connect(client, db_session, extra=WRITE, scope=SCOPES)
    call(client, tokens, "request_letter_sending", letter_id=_write(client, tokens)["letter_id"])
    item = db_session.query(AttentionItem).filter_by(kind=ai.KIND_LETTER).one()
    assert "Stadtwerke" not in item.question
    assert "Stadtwerke" not in str(_question_block(db_session, item, OWNER, "en"))
    path = issue_answer_link(db_session, item, OWNER).split("/a/")[1]
    page = client.get(f"/a/{path}").text
    assert "Stadtwerke" not in page and "Zählerstand" not in page
