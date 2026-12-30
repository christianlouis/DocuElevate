"""Tax suggestions follow the person's own answers: rules at once, the AI after every ten. Invented data only."""

import json
import re
from contextlib import contextmanager, nullcontext

import pytest

from app.api.api_tokens import generate_api_token, hash_token
from app.config import settings
from app.models import ApiToken, FileRecord, TaxItem, TaxReview
from app.tasks.tax_review import review_tax_suggestions
from app.utils import tax_review
from app.utils.tax_items import replace_ai_items
from app.utils.tax_learning import similar_key
from tests.next_pages import make_letter, make_tribe
from tests.next_pages import signed_in as signed_in_page

YEAR = 2025
SHOP = {"correspondent": "Office Shop GmbH", "kommunikationsart": "Rechnung"}


@pytest.fixture(autouse=True)
def people(db_session, monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    for name in ("queue_sidecar_refresh", "queue_after_confirm", "queue_property_index"):
        monkeypatch.setattr(f"app.api.tax_items.{name}", lambda *args: None)
    monkeypatch.setattr("app.api.tax_folder.queue_after_confirm", lambda *args: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture
def started(monkeypatch) -> list[int]:
    """Switch the AI look on and collect the runs instead of sending them to a worker."""
    runs: list[int] = []
    monkeypatch.setattr(settings, "tax_review_ai_enabled", True)
    monkeypatch.setattr("app.tasks.tax_review.review_tax_suggestions.delay", runs.append)
    return runs


@contextmanager
def signed_in(client, user: str):
    """Sign in and send the CSRF token of a page with every request, as the scripts of the pages do."""
    with signed_in_page(client, user):
        page = client.get(f"/tax/{YEAR}").text
        client.headers["X-CSRF-Token"] = re.search(r'name="csrf-token" content="(\w+)"', page).group(1)
        yield
    del client.headers["X-CSRF-Token"]


def _entry(db, category="business_expense", owner="anna", details=None, **fields) -> TaxItem:
    details = SHOP if details is None else details
    letter = make_letter(
        db, owner, "Letter", "sonntag" if owner in ("anna", "ben") else "other", ai_metadata=json.dumps(details)
    )
    values = {"tax_year": YEAR, "status": "suggested", "source": "ai", "person_owner_id": owner, **fields}
    item = TaxItem(file_id=letter, owner_id=owner, category=category, **values)
    db.add(item)
    db.commit()
    return item


def _answer(client, item: TaxItem, category: str | None, user="anna"):
    body = {"status": "confirmed", "category": category} if category else {"status": "rejected"}
    with signed_in(client, user):
        response = client.patch(f"/api/tax-items/{item.id}", json=body)
    assert response.status_code == 200, response.text


def _now(db, item: TaxItem) -> tuple:
    db.refresh(item)
    return item.category, item.status, item.advice, bool(item.advice_out)


def test_similar_letters_have_one_sender_and_one_kind():
    key = similar_key(SHOP)
    assert key and key == similar_key({"absender": "OFFICE SHOP", "kommunikationsart": "rechnung"})
    assert key != similar_key({**SHOP, "kommunikationsart": "Vertrag"})
    assert similar_key({"correspondent": "Unknown", "kommunikationsart": "Rechnung"}) == ""


def test_two_equal_answers_change_the_open_suggestions(client, db_session):
    first, second, third = (_entry(db_session) for _ in range(3))
    elsewhere = _entry(db_session, details={**SHOP, "correspondent": "Bakery"})
    _answer(client, first, "work_expenses")
    assert _now(db_session, third) == ("business_expense", "suggested", None, False)
    _answer(client, second, "work_expenses")
    assert _now(db_session, third) == ("work_expenses", "suggested", "answers", False)
    assert (third.first_category, third.purpose) == ("business_expense", "employee")
    assert _now(db_session, elsewhere) == ("business_expense", "suggested", None, False)

    # Changing one's mind takes the suggestion back.
    _answer(client, second, "business_expense")
    assert _now(db_session, third) == ("business_expense", "suggested", None, False)
    assert third.purpose == "business"


def test_no_is_said_to_a_group(client, db_session):
    first, second, third = (_entry(db_session) for _ in range(3))
    income = _entry(db_session, "business_income")
    _answer(client, first, None)
    _answer(client, second, None)
    assert _now(db_session, third) == ("business_expense", "suggested", "answers", True)
    assert _now(db_session, income) == ("business_income", "suggested", None, False)
    # The group button of the classic page does not confirm what should stay out.
    with signed_in(client, "anna"):
        client.post("/api/tax-folder/bulk-confirm", json={"year": YEAR, "person": "anna"})
    assert _now(db_session, third)[1] == "suggested"
    assert _now(db_session, income)[1] == "confirmed"


def test_answers_stay_with_the_person(client, db_session):
    of_ben, of_zoe = _entry(db_session, owner="ben"), _entry(db_session, owner="zoe")
    for _ in range(2):
        _answer(client, _entry(db_session), "work_expenses")
    assert _now(db_session, of_ben)[0] == _now(db_session, of_zoe)[0] == "business_expense"


def test_a_new_letter_gets_the_learned_suggestion(client, db_session):
    for _ in range(2):
        _answer(client, _entry(db_session), "work_expenses")
    record = db_session.get(FileRecord, make_letter(db_session, "anna", "New", "sonntag", ai_metadata=json.dumps(SHOP)))
    suggestion = {
        "tax_year": YEAR, "category": "business_expense", "purpose": "business",
        "amount_cents": 100, "note": None, "confidence": 80,
    }  # fmt: skip
    assert replace_ai_items(db_session, record, suggestion, SHOP) == 1
    item = db_session.query(TaxItem).filter_by(file_id=record.id).one()
    assert _now(db_session, item) == ("work_expenses", "suggested", "answers", False)
    # Read again after an answer: the first group is known and is not suggested once more.
    _answer(client, item, "health")
    assert replace_ai_items(db_session, record, suggestion, SHOP) == 0


def test_several_answers_at_once(client, db_session):
    one, two, done = _entry(db_session), _entry(db_session), _entry(db_session, status="confirmed", source="user")
    body = {
        "answers": [
            {"id": one.id, "category": "travel"},
            {"id": two.id, "category": None},
            {"id": done.id, "category": None},
        ]
    }
    with signed_in(client, "anna"):
        assert client.post("/api/tax-items/answers", json=body).json() == {"answered": [one.id, two.id]}
        bad = {"answers": [{"id": one.id, "category": "holiday"}]}
        assert client.post("/api/tax-items/answers", json=bad).status_code == 422
    assert _now(db_session, one)[:2] == ("travel", "confirmed")
    assert _now(db_session, two)[1] == "rejected"
    assert _now(db_session, done)[1] == "confirmed"


def test_nobody_answers_for_others(client, db_session):
    mine, theirs = _entry(db_session), _entry(db_session, owner="zoe")
    body = {"answers": [{"id": mine.id, "category": "travel"}, {"id": theirs.id, "category": "travel"}]}
    with signed_in(client, "anna"):
        assert client.post("/api/tax-items/answers", json=body).status_code == 404
    db_session.rollback()
    assert _now(db_session, mine)[1] == _now(db_session, theirs)[1] == "suggested"


def test_an_assistant_does_not_answer(client, db_session):
    item = _entry(db_session)
    token = generate_api_token()
    db_session.add(ApiToken(owner_id="anna", name="t", token_hash=hash_token(token), token_prefix=token[:12]))
    db_session.commit()
    body = {"answers": [{"id": item.id, "category": "travel"}]}
    answer = client.post("/api/tax-items/answers", json=body, headers={"Authorization": f"Bearer {token}"})
    assert answer.status_code == 403
    assert _now(db_session, item)[1] == "suggested"


# ── The AI ──


def _answer_many(client, db, count: int) -> None:
    items = [_entry(db, details={**SHOP, "correspondent": f"Sender {number}"}) for number in range(count)]
    with signed_in(client, "anna"):
        body = {"answers": [{"id": item.id, "category": "work_expenses"} for item in items]}
        assert client.post("/api/tax-items/answers", json=body).status_code == 200


def test_the_ai_looks_again_after_every_ten_answers(client, db_session, started):
    _entry(db_session, details={**SHOP, "correspondent": "Bakery"})
    _answer_many(client, db_session, 9)
    assert started == []
    _answer_many(client, db_session, 1)
    assert len(started) == 1
    with signed_in(client, "anna"):
        assert client.get(f"/api/tax-folder/review?year={YEAR}&person=anna").json() == {"running": True}
    with signed_in(client, "zoe"):
        assert client.get(f"/api/tax-folder/review?year={YEAR}&person=anna").json() == {"running": False}
    db_session.get(TaxReview, started[0]).state = "done"
    db_session.commit()
    _answer_many(client, db_session, 9)
    assert len(started) == 1
    _answer_many(client, db_session, 1)
    assert len(started) == 2


@pytest.mark.parametrize("off", ["switch", "account", "nothing open"])
def test_no_ai_when_it_is_off_or_useless(client, db_session, started, monkeypatch, off):
    if off != "nothing open":
        _entry(db_session, details={**SHOP, "correspondent": "Bakery"})
    if off == "switch":
        monkeypatch.setattr(settings, "tax_review_ai_enabled", False)
    if off == "account":
        monkeypatch.setattr(tax_review, "ai_enabled_for_owner", lambda *args, **kwargs: False)
    _answer_many(client, db_session, 10)
    assert started == [] and db_session.query(TaxReview).count() == 0


def _run(db, monkeypatch, reply) -> tuple[TaxReview, list]:
    asked: list = []

    def model(record, messages, level, **kwargs):
        asked.append((messages, kwargs))
        return (reply() if callable(reply) else reply), "small"

    monkeypatch.setattr(settings, "tax_review_ai_enabled", True)
    monkeypatch.setattr(tax_review, "ask_model", model)
    review = TaxReview(owner_id="anna", person_owner_id="anna", tax_year=YEAR, answers=10, state="pending")
    db.add(review)
    db.commit()
    tax_review.run(db, int(review.id))
    db.refresh(review)
    return review, asked


def _reply(*letters: tuple) -> str:
    return json.dumps({"letters": [{"id": i, "group": group, "reason": reason} for i, group, reason in letters]})


def test_the_ai_changes_suggestions_only(client, db_session, monkeypatch):
    _answer(client, _entry(db_session, details={**SHOP, "title": "Pens for work"}), "work_expenses")
    moved, out, kept, private = (
        _entry(db_session, details={"title": title, "correspondent": title})
        for title in ("Paper", "Toys", "Desk", "Secret illness")
    )
    db_session.get(FileRecord, private.file_id).protection_level = "E"
    income = _entry(db_session, "business_income", details={"title": "Own invoice", "correspondent": "Anna"})
    db_session.commit()
    reply = _reply(
        (moved.id, "work_expenses", " Like the\npens "),
        (out.id, "out", "You never keep toys"),
        (kept.id, "holiday", "unknown group"),
        (private.id, "health", "was not sent"),
        (income.id, "business_expense", "was not sent"),
    )
    review, asked = _run(db_session, monkeypatch, reply)
    assert (review.state, review.looked_at, review.changed) == ("done", 3, 2)
    assert _now(db_session, moved) == ("work_expenses", "suggested", "ai", False)
    assert moved.advice_reason == "Like the pens"
    assert _now(db_session, out) == ("business_expense", "suggested", "ai", True)
    assert _now(db_session, kept) == ("business_expense", "suggested", None, False)
    [(messages, options)] = asked
    prompt = messages[1]["content"]
    assert options == {"several": True}
    assert '"suggested": "business_expense", "answer": "work_expenses"' in prompt and "Pens for work" in prompt
    assert "Secret illness" not in prompt and "Own invoice" not in prompt


def test_an_answer_given_meanwhile_wins(client, db_session, monkeypatch):
    _answer(client, _entry(db_session), "work_expenses")
    item = _entry(db_session, details={"title": "Paper", "correspondent": "Paper"})

    def reply() -> str:
        _answer(client, item, "health")
        return _reply((item.id, "travel", "Because"))

    _run(db_session, monkeypatch, reply)
    assert _now(db_session, item) == ("health", "confirmed", None, False)


def test_a_failed_look_changes_nothing(client, db_session, monkeypatch):
    _answer(client, _entry(db_session), "work_expenses")
    item = _entry(db_session, details={"title": "Paper", "correspondent": "Paper"})
    review, _ = _run(db_session, monkeypatch, "no idea")
    assert review.state == "failed"
    assert _now(db_session, item) == ("business_expense", "suggested", None, False)
    assert tax_review.run(db_session, int(review.id)) == "skipped"


def test_the_switch_is_off_by_default_and_the_worker_checks_it(db_session, monkeypatch):
    assert settings.tax_review_ai_enabled is False
    monkeypatch.setattr(tax_review, "ask_model", lambda *args, **kwargs: pytest.fail("asked"))
    review = TaxReview(owner_id="anna", person_owner_id="anna", tax_year=YEAR, answers=10, state="pending")
    db_session.add(review)
    db_session.commit()
    assert tax_review.run(db_session, int(review.id)) == "done"
    monkeypatch.setattr("app.tasks.tax_review.SessionLocal", lambda: nullcontext(db_session))
    assert review_tax_suggestions(int(review.id)) == "skipped"
