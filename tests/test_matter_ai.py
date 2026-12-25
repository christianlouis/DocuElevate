"""What the AI thinks of the question whether two letters belong together (#1936): asked again until it is sure, shown, never acted on."""

import json
from datetime import date

import pytest

from app.config import settings
from app.models import AttentionItem, DocumentReference, FileRecord, UserProfile
from app.tasks import matters as task
from app.utils import attention_items as ai
from app.utils import matter_ai, summary_ai
from app.utils.decision_cards import card_details

pytestmark = pytest.mark.unit

NUMBER = "R2502135"
GOOD = '{"answer": "no", "reason": "The older letter only lists the bill."}'


def _letter(db, title, day, content, **values) -> FileRecord:
    record = FileRecord(
        filehash=title, original_filename=f"{title}.pdf", local_filename=f"/tmp/{title}.pdf", file_size=1,
        owner_id="anna", ocr_text=content, ai_metadata=json.dumps({"title": title, "language": "de"}),
        **{"protection_level": "B", **values},
    )  # fmt: skip
    db.add(record)
    db.flush()
    db.add(
        DocumentReference(
            file_id=record.id, owner_id="anna", kind="invoice", value=NUMBER, value_key=NUMBER, letter_date=day
        )
    )
    return record


def _question(db, *, matters=(), **older) -> AttentionItem:
    old = _letter(db, "Audit", date(2025, 12, 13), f"AUDIT-TEXT bill {NUMBER} in a list", **older)
    new = _letter(db, "Refund", date(2026, 11, 27), f"REFUND-TEXT of bill {NUMBER}")
    item = ai.produce_matter(db, new, {"rule": "gap", "keys": [NUMBER], "other": old.id, "matters": list(matters)})
    db.commit()
    return item


class Provider:
    def __init__(self, answer=GOOD):
        self.answer, self.prompts = answer, []

    def chat_completion(self, messages, **_):
        self.prompts.append(messages[-1]["content"])
        if isinstance(self.answer, Exception):
            raise self.answer
        if isinstance(self.answer, list):
            return self.answer[(len(self.prompts) - 1) % len(self.answer)]
        return self.answer


@pytest.fixture
def provider(monkeypatch):
    fake = Provider()
    monkeypatch.setattr("app.utils.ai_provider.instance_provider", lambda *a, **k: fake)
    monkeypatch.setattr(summary_ai, "effective_ai_config", lambda *a, **k: None)
    monkeypatch.setattr(matter_ai, "ai_enabled_for_file", lambda *a, **k: True)
    return fake


def test_an_opinion_is_stored_once_and_shown_with_its_reason(db_session, provider):
    item = _question(db_session)
    assert matter_ai.add_opinions(db_session) == 1
    assert matter_ai.add_opinions(db_session) == 0 and len(provider.prompts) == matter_ai.ASKS
    prompt = provider.prompts[0]
    assert prompt.index("AUDIT-TEXT") < prompt.index("REFUND-TEXT") and "in German" in prompt
    record = db_session.get(FileRecord, item.file_id)
    card = card_details(db_session, item, record, "en")
    assert card.recommended == "matter_no"
    assert card.reason == "The AI thinks: rather no. The older letter only lists the bill."
    assert (item.state, item.answer_key) == ("open", None)  # the person decides
    assert "only lists" not in json.dumps(ai.item_to_dict(item))  # assistants and webhooks do not get it


def test_the_reason_is_in_the_language_of_the_person(db_session, provider):
    db_session.add(UserProfile(user_id="anna", preferred_language="fr"))
    _question(db_session)
    matter_ai.add_opinions(db_session)
    assert "in French" in provider.prompts[0]


def test_replies_that_differ_count_as_unsure_with_both_reasons(db_session, provider):
    yes = '{"answer": "yes", "reason": "Both name the bill."}'
    provider.answer = [yes, yes, GOOD]
    item = _question(db_session)
    assert matter_ai.add_opinions(db_session) == 1 and len(provider.prompts) == 3
    card = card_details(db_session, item, None, "de")
    assert card.recommended is None and "unsicher" in card.reason
    assert "Für Ja: Both name the bill." in card.reason
    assert "Für Nein: The older letter only lists the bill." in card.reason


def test_an_opinion_from_a_single_call_is_asked_again(db_session, provider):
    item = _question(db_session)
    item.context = json.dumps({**ai.context_of(item), "ai": {"answer": "yes", "reason": "Old.", "model": "m"}})
    db_session.commit()
    assert matter_ai.add_opinions(db_session) == 1 and matter_ai.add_opinions(db_session) == 0
    db_session.refresh(item)
    assert ai.context_of(item)["ai"]["answer"] == "no"


def test_unsure_recommends_nothing_but_says_why(db_session, provider):
    provider.answer = '```json\n{"answer": "unsure", "reason": "The second page is missing."}\n```'
    item = _question(db_session)
    matter_ai.add_opinions(db_session)
    card = card_details(db_session, item, None, "de")
    assert card.recommended is None and card.reason == "Die KI ist unsicher. The second page is missing."


@pytest.mark.parametrize("answer", ["Yes.", '{"answer": "maybe", "reason": "x"}', '{"answer": "yes"}', TimeoutError()])
def test_a_useless_reply_is_tried_three_times_only(db_session, provider, answer):
    provider.answer = answer
    item = _question(db_session)
    for _ in range(5):
        assert matter_ai.add_opinions(db_session) == 0
    assert len(provider.prompts) == 3
    db_session.refresh(item)
    assert card_details(db_session, item, None, "en").reason == ""


@pytest.mark.security
def test_letters_the_ai_may_not_read_are_never_sent(db_session, provider, monkeypatch):
    item = _question(db_session)
    older = ai.context_of(item)["other"]
    monkeypatch.setattr(matter_ai, "ai_enabled_for_file", lambda file_id, *a: file_id != older)
    assert matter_ai.add_opinions(db_session) == 0
    monkeypatch.setattr(matter_ai, "ai_enabled_for_file", lambda *a, **k: True)
    for column, value in (("protection_level", "E"), ("owner_id", "ben")):
        record = db_session.get(FileRecord, older)
        before = getattr(record, column)
        setattr(record, column, value)
        db_session.commit()
        assert matter_ai.add_opinions(db_session) == 0
        setattr(record, column, before)
        db_session.commit()
    assert provider.prompts == []


@pytest.mark.security
def test_the_opinion_goes_when_the_other_letter_belongs_to_somebody_else(db_session, provider):
    item = _question(db_session)
    matter_ai.add_opinions(db_session)
    db_session.get(FileRecord, ai.context_of(item)["other"]).owner_id = "ben"
    db_session.commit()
    card = card_details(db_session, item, None, "en")
    assert card.reason == "" and card.recommended is None


@pytest.mark.security
def test_two_letters_never_use_the_key_that_allows_training(db_session, provider, monkeypatch):
    seen = []
    real = summary_ai.ai_file_scope
    monkeypatch.setattr(summary_ai, "ai_file_scope", lambda file_id: seen.append(file_id) or real(file_id))
    _question(db_session)
    matter_ai.add_opinions(db_session)
    assert set(seen) == {None}


def test_a_choice_between_matters_gets_no_opinion(db_session, provider):
    _question(db_session, matters=(1, 2))
    assert matter_ai.add_opinions(db_session) == 0 and provider.prompts == []


def test_an_answer_given_meanwhile_is_not_touched(db_session, provider, monkeypatch):
    item = _question(db_session)

    def answered(*_a, **_k):
        item.state = "answered"
        db_session.commit()
        return {"answer": "yes", "reason": "x", "model": "m"}

    monkeypatch.setattr(matter_ai, "judge", answered)
    assert matter_ai.add_opinions(db_session) == 0
    db_session.refresh(item)
    assert "ai" not in ai.context_of(item)


def test_nothing_is_asked_while_the_switch_is_off(monkeypatch):
    assert settings.matters_ai_enabled is False
    monkeypatch.setattr(task, "add_opinions", lambda db: pytest.fail("asked"))
    assert task.judge_matter_questions() == 0
    monkeypatch.setattr(settings, "matters_ai_enabled", True)
    monkeypatch.setattr(task, "add_opinions", lambda db: 2)
    assert task.judge_matter_questions() == 2
