"""The yardstick for every question: all there is to know stands on it, and no answer is offered that cannot help."""

import json
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from app.config import settings
from app.models import (
    AttentionItem,
    DocumentFact,
    DocumentSplitProposal,
    FileProcessingStep,
    FileRecord,
    InboundAddress,
    InboundMail,
    UserIntegration,
)
from app.services import reply_drafts
from app.utils import attention_items as ai
from app.utils.answer_links import issue_answer_link
from app.utils.attention_digest import _question_block
from app.utils.attention_feed import confirmation, feed_entry, push_category
from app.utils.fact_reminders import instance_now
from app.utils.logging import log_task_progress
from tests.next_pages import make_letter, signed_in
from tests.test_decision_cards import CARDS, _open, _review

IBAN = "DE89370400440532013000"


@pytest.fixture(autouse=True)
def accounts(monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")


def _delivery(db, *errors, owner="anna") -> AttentionItem:
    letter = make_letter(db, owner, "Letter", protection_level="A")
    item = None
    for number, error in enumerate(errors):
        place = UserIntegration(
            owner_id=owner, direction="DESTINATION", integration_type="DROPBOX", name=f"Place {number}", config="{}"
        )
        db.add(place)
        db.flush()
        step = f"upload_to_user_integration_{place.id}"
        db.add(FileProcessingStep(file_id=letter, step_name=step, status="failure", error_message=error))
        db.flush()
        item = ai.produce_delivery(db, letter, step)
    db.commit()
    return item


def _due(db, days=2, kind="payment_due", **fields) -> AttentionItem:
    letter = make_letter(db, "anna", "Bill", protection_level="A")
    due = instance_now().date() + timedelta(days=days)
    fact = DocumentFact(file_id=letter, owner_id="anna", kind=kind, label="Annual fee", due_date=due, **fields)
    db.add(fact)
    db.flush()
    item = ai.produce_fact_due(db, fact, db.get(FileRecord, letter))
    db.commit()
    return item


def _scan(db, *parts, owner="anna") -> AttentionItem:
    scan = make_letter(db, owner, "Scan", protection_level="A")
    pages = parts[-1]["end_page"] + 1
    row = {"status": "needs_review", "detector_version": 1, "page_count": pages, "part_count": len(parts)}
    db.add(DocumentSplitProposal(file_id=scan, parts=json.dumps({"parts": list(parts)}), **row))
    item = ai.produce_split(db, scan)
    db.commit()
    return item


def _mail(db, tmp_path, monkeypatch, *names, reason="unknown_sender") -> AttentionItem:
    message = EmailMessage()
    message.set_content("Hello")
    for name in names:
        message.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename=name)
    path = tmp_path / "mail.eml"
    path.write_bytes(message.as_bytes())
    monkeypatch.setattr("app.services.inbound_mail._storage_dir", lambda: tmp_path)
    mail = InboundMail(
        owner_id="anna",
        provider="test",
        message_key="k",
        sender="shop@example.com",
        subject="Your order",
        raw_path=str(path),
        state="held",
        hold_reason=reason,
        received_at=datetime(2026, 12, 20, 9, tzinfo=timezone.utc),
    )
    db.add(mail)
    db.flush()
    item = ai.produce_mail(db, mail, InboundAddress(owner_id="anna"))
    db.commit()
    return item


def _assistant_letter(db) -> AttentionItem:
    draft = reply_drafts.create_letter(db, "anna", assistant="Claude")
    address = {"name": "City", "street": "Main St 1", "zip": "10115", "city": "Berlin"}
    reply_drafts.change(db, draft, {"recipient": address, "subject": "Meter", "body": "Hello"}, remember=False)
    wish = {"state": "open", "registered": "drop", "color": False, "duplex": True, "pages": 1, "price_cents": 415}
    draft.content = json.dumps({**reply_drafts.content_of(draft), "request": wish})
    item = ai.produce_letter(db, draft, "Claude")
    db.commit()
    return item


SITUATIONS = {
    "review": lambda db, tmp, patch: _review(db),
    "review, nothing doubtful": lambda db, tmp, patch: _review(db, ocr_text="Stadtwerke, 03.11.2026. " * 20),
    "review, nothing found": lambda db, tmp, patch: _review(db, details={}),
    "review, photo": lambda db, tmp, patch: _review(db, details={"image_description": "A wet wall"}),
    "split": lambda db, tmp, patch: _scan(db, {"start_page": 0, "end_page": 1}, {"start_page": 2, "end_page": 2}),
    "split, one piece": lambda db, tmp, patch: _scan(db, {"start_page": 0, "end_page": 3}),
    "delivery": lambda db, tmp, patch: _delivery(db, "Connection timed out"),
    "delivery, sign-in": lambda db, tmp, patch: _delivery(db, "401 Unauthorized"),
    "delivery, several": lambda db, tmp, patch: _delivery(db, "401 Unauthorized", "Connection timed out"),
    "delivery, no reason": lambda db, tmp, patch: _delivery(db, ""),
    "payment": lambda db, tmp, patch: _due(db, amount_cents=500, currency="EUR"),
    "payment over": lambda db, tmp, patch: _due(db, days=-1, amount_cents=500, currency="EUR"),
    "deadline": lambda db, tmp, patch: _due(db, kind="deadline", evidence="Reply by Friday"),
    "mail": lambda db, tmp, patch: _mail(db, tmp, patch, "order.pdf"),
    "mail, empty": _mail,
    "letter of an assistant": lambda db, tmp, patch: _assistant_letter(db),
}


@pytest.mark.parametrize("name", SITUATIONS)
def test_every_question_can_be_decided_from_what_it_says(db_session, tmp_path, monkeypatch, name):
    entry = feed_entry(db_session, SITUATIONS[name](db_session, tmp_path, monkeypatch), "en")
    known = [entry["background"], entry["reason"], *entry["lines"], *(one["value"] for one in entry["fields"])]
    assert any(known)
    answers = ai.without_later(entry["options"])
    assert answers and all(one["label"] and one["consequence"] for one in answers)
    assert "decision_cards." not in str(entry) and "attention_items." not in str(entry)
    if entry["recommended"]:
        assert entry["reason"] and entry["recommended"] in {one["key"] for one in answers}


# -- failed deliveries ---------------------------------------------------------


def test_sending_again_is_not_offered_where_it_cannot_help(db_session):
    item = _delivery(db_session, "401 Unauthorized")
    assert "retry" not in {one["key"] for one in feed_entry(db_session, item, "en")["options"]}
    assert push_category(db_session, item) is None
    block = _question_block(db_session, item, "anna", "en")
    assert block.links == [] and any("sign-in" in note for note in block.notes)
    assert all(f"/attention/cards?first={item.id}" in url for label, url in block.more if "open" in label)
    mixed = _delivery(db_session, "401 Unauthorized", "Connection timed out")
    assert "retry" in {one["key"] for one in feed_entry(db_session, mixed, "en")["options"]}
    assert push_category(db_session, mixed) == "attention_delivery"


def test_the_question_goes_away_when_the_document_got_there(db_session, monkeypatch):
    item = _delivery(db_session, "Connection timed out", "Connection timed out")
    other = _delivery(db_session, "Connection timed out", owner="ben")
    first, second = ai.context_of(item)["steps"]
    monkeypatch.setattr("app.utils.logging.SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    log_task_progress("t1", first, "success", "there", file_id=item.file_id)
    assert item.state == ai.STATE_OPEN
    assert [one["place"] for one in feed_entry(db_session, item, "en")["problems"]] == ["Place 1"]
    log_task_progress("t2", second, "skipped", "left out", file_id=item.file_id)
    assert item.state == ai.STATE_OBSOLETE and item.answer_key is None
    assert other.state == ai.STATE_OPEN


def test_what_settled_itself_is_swept_away(db_session):
    done, running, failed = (_delivery(db_session, "Connection timed out") for _ in range(3))
    for item, status in ((done, "success"), (running, "in_progress")):
        db_session.query(FileProcessingStep).filter_by(file_id=item.file_id).update({"status": status})
    letter = make_letter(db_session, "anna", "Letter")
    gone = ai.open_item(
        db_session,
        kind=ai.KIND_MATTER,
        owner_id="anna",
        file_id=letter,
        question="?",
        options=[{"key": key, "label": key} for key in ("matter_yes", "matter_no")],
        context={"other": 999_999},
    )
    db_session.commit()
    assert ai.close_settled(db_session) == 2
    assert [one.state == ai.STATE_OPEN for one in (done, gone, running, failed)] == [False, False, True, True]
    assert "right now" in feed_entry(db_session, running, "en")["reason"]


def test_only_what_failed_is_sent_again(db_session, monkeypatch):
    item = _delivery(db_session, "Connection timed out", "Connection timed out")
    first, second = ai.context_of(item)["steps"]
    db_session.query(FileProcessingStep).filter_by(step_name=first).update({"status": "success"})
    db_session.commit()
    assert ai.failed_steps(db_session, item) == [second]


# -- dates ---------------------------------------------------------------------


@pytest.mark.parametrize(("days", "words"), [(-1, "was due on"), (0, "is due today"), (3, "is due on")])
def test_a_date_that_has_passed_is_not_called_due_soon(db_session, days, words):
    question = ai.describe(db_session, _due(db_session, days=days), "en")[0]
    assert words in question and "soon" not in question


def test_the_words_fit_what_the_letter_asks_for(db_session):
    question, options = ai.describe(db_session, _due(db_session), "de")
    assert question.endswith("Schon bezahlt?") and options[0]["label"] == "Bezahlt"
    question, options = ai.describe(db_session, _due(db_session, kind="deadline"), "de")
    assert question.endswith("Erledigt?") and options[0]["label"] == "Erledigt"
    hidden = ai.describe(db_session, _due(db_session), "de", hide_title=True)
    assert "Annual fee" not in hidden[0] and hidden[1][0]["label"] == "Erledigt"


def test_a_wrong_date_can_be_dropped_and_brought_back(db_session):
    item = _due(db_session)
    fact = db_session.get(DocumentFact, ai.context_of(item)["fact_id"])
    result = ai.answer_question(db_session, item.id, ai.DROP, "anna", "web")[1]
    assert fact.status == "dismissed" and item.state != ai.STATE_OPEN
    assert "off your list" in confirmation(db_session, item, ai.DROP, result, "en")
    assert ai.undo_answer(db_session, item, "anna")
    assert fact.status == "open" and item.state == ai.STATE_OPEN


def test_an_older_question_gets_the_new_answers(db_session):
    item = _due(db_session)
    item.options = json.dumps([{"key": "done", "label": "Done"}])
    db_session.commit()
    ai.produce_due_facts(db_session, instance_now().date())
    assert {"done", "remind_3d", "drop"} <= {one["key"] for one in ai.options_of(item)}


def test_what_the_letter_says_stands_on_the_card(db_session, client):
    from app.utils.encryption import encrypt_value

    item = _due(
        db_session,
        amount_cents=5550,
        currency="EUR",
        payee="City",
        payment_reference="R-1",
        iban=encrypt_value(IBAN),
        evidence="Please pay by Friday",
        confidence=30,
    )
    entry = feed_entry(db_session, item, "en")
    assert all(word in entry["background"] for word in ("55.50 EUR", "To City", "R-1"))
    assert "Please pay by Friday" in entry["lines"][0] and "not sure" in entry["lines"][1]
    assert IBAN not in str(entry)
    page = _open(client)
    fact_id = ai.context_of(item)["fact_id"]
    assert f'href="/upcoming?pay={fact_id}"' in page and IBAN not in page and "Please pay by Friday" in page
    assert "/upcoming?pay=" not in _open(client, user="ben")


# -- details, stacks and mails -------------------------------------------------


def test_a_photo_is_not_asked_for_a_sender(db_session, client):
    entry = feed_entry(db_session, _review(db_session, details={"image_description": "A wet wall"}), "en")
    assert entry["recommended"] == "ok" and "picture" in entry["reason"]
    assert not any(one["doubt"] for one in entry["fields"])
    page = _open(client)
    assert "picture without" in page and 'name="absender"' in page and "is-doubtful" not in page


def test_a_stack_shows_its_letters(db_session, client):
    kinds = [{"kind": f"Kind {n}", "start_page": n, "end_page": n, "confidence": 0.4 if n else 0.9} for n in range(14)]
    item = _scan(db_session, *kinds)
    entry = feed_entry(db_session, item, "en")
    assert entry["question"] == '"Scan" probably holds 14 letters. Split it?'
    assert entry["lines"][0] == "Kind 0 · page 1" and entry["lines"][1] == "Kind 1 · page 2 · uncertain"
    assert len(entry["parts"]) == 12 and entry["lines"][-1] == "And 2 more letters"
    page = _open(client)
    assert "Kind 11" in page and "Kind 12" not in page and "And 2 more letters" in page
    assert f"/api/files/{item.file_id}/pages/12/thumbnail" in page
    assert page.count(f'href="/files/splits?scan={item.file_id}"') >= 2 and "Split differently" in page
    assert "Kind 1" not in _open(client, user="ben")


def test_one_piece_is_not_called_a_split(db_session):
    question, options = ai.describe(db_session, _scan(db_session, {"start_page": 0, "end_page": 3}), "de")
    assert "ein einziges Dokument" in question
    assert [one["label"] for one in options[:2]] == ["Ja, ein Dokument", "Nein, das stimmt nicht"]


def test_a_mail_names_its_files(db_session, tmp_path, monkeypatch):
    entry = feed_entry(db_session, _mail(db_session, tmp_path, monkeypatch, "order.pdf", "terms.pdf"), "en")
    assert entry["lines"] == ["Attached: order.pdf", "Attached: terms.pdf"] and "2026" in entry["background"]
    assert entry["recommended"] is None
    assert ai.describe(db_session, db_session.query(AttentionItem).one(), "de")[0].startswith("Post von shop@")


def test_a_mail_without_a_file_has_nothing_to_take_in(db_session, tmp_path, monkeypatch):
    entry = feed_entry(db_session, _mail(db_session, tmp_path, monkeypatch), "en")
    assert entry["recommended"] == "reject" and "No file" in entry["lines"][0]


# -- the link in the daily mail ------------------------------------------------


def test_the_page_behind_a_link_says_the_same(db_session, client):
    item = _due(db_session, amount_cents=5550, currency="EUR", evidence="Please pay by Friday")
    path = issue_answer_link(db_session, item, "anna").split("/a/")[1]
    page = client.get(f"/a/{path}").text
    assert "55.50 EUR" in page and "Please pay by Friday" in page and "does not pay" in page


def test_the_page_behind_a_link_hides_a_private_letter(db_session, client):
    item = _due(db_session, amount_cents=5550, currency="EUR", evidence="Please pay by Friday")
    db_session.get(FileRecord, item.file_id).is_private = True
    db_session.commit()
    path = issue_answer_link(db_session, item, "anna").split("/a/")[1]
    page = client.get(f"/a/{path}").text
    assert "55.50" not in page and "Friday" not in page and "Annual fee" not in page


def test_the_stack_opens_at_the_right_scan(db_session, client):
    item = _scan(db_session, {"start_page": 0, "end_page": 1}, {"start_page": 2, "end_page": 2})
    assert ai.web_url(item) == f"/files/splits?scan={item.file_id}"
    with signed_in(client, "anna"):
        assert client.get(f"{CARDS}?kind=split").status_code == 200


def test_dates_of_the_day_use_the_clock_of_the_instance():
    assert ai._when(date(2000, 1, 1)) == "over"
