"""One task that several letters name: shown once, counted once, settled once."""

import datetime as dt
import json

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AttentionItem, Contract, ContractDocument, DocumentFact, FileRecord
from app.services import same_tasks
from app.services.same_tasks import repeated, twins
from app.utils import attention_items as ai
from app.utils.attention_items import KIND_FACT_DUE
from app.utils.fact_reminders import collect
from app.utils.tribe_scope import ensure_document_scope
from app.utils.upcoming import group_for
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe
from tests.next_pages import signed_in as signed_in_as

TODAY = dt.date.today()
SOON = TODAY + dt.timedelta(days=2)


def _fact(
    db: Session,
    label: str,
    due: dt.date | None = SOON,
    *,
    sender: str | None = "Stadtwerke",
    owner: str = "alice",
    file: FileRecord | None = None,
    **fields,
) -> DocumentFact:
    if file is None:
        tenant, tribe = ensure_document_scope(db, owner)
        file = FileRecord(
            filehash=f"h{db.query(FileRecord).count()}",
            original_filename="a.pdf",
            local_filename="a.pdf",
            document_title=f"Letter {db.query(FileRecord).count() + 1}",
            owner_id=owner,
            tenant_id=tenant,
            tribe_id=tribe,
            file_size=1,
            ai_metadata=json.dumps({"correspondent": sender}),
        )
        db.add(file)
        db.flush()
    values = {"kind": "payment_due", "status": "open", "source": "ai", **fields}
    if values.get("amount_cents"):
        values.setdefault("currency", "EUR")
    fact = DocumentFact(file_id=file.id, owner_id=owner, label=label, due_date=due, **values)
    db.add(fact)
    db.commit()
    return fact


def _tasks(db: Session) -> int:
    query = db.query(DocumentFact).join(FileRecord, FileRecord.id == DocumentFact.file_id)
    return query.count() - len(repeated(db, query))


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    for name in ("app.utils.start_page", "app.utils.upcoming"):
        monkeypatch.setattr(f"{name}.cache_get", lambda key: None)
        monkeypatch.setattr(f"{name}.cache_set", lambda *args, **kwargs: None)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        # The wording differs, the number is the same.
        (
            {"label": "Monthly instalment", "amount_cents": 14700, "payment_reference": "Vertragskonto 30071425"},
            {"label": "The bill is due", "amount_cents": 14700, "payment_reference": "30071425"},
        ),
        # The minutes of the meeting name no number.
        (
            {"label": "Share of the levy", "amount_cents": 18050, "payment_reference": "1-10103-1024902"},
            {"label": "Second instalment for the roof", "amount_cents": 18050},
        ),
        # The sender is spelled differently, the payee is not.
        (
            {"label": "Bill", "amount_cents": 100, "sender": "EVL", "payee": "Energie GmbH"},
            {"label": "Bill", "amount_cents": 100, "sender": "Energie", "payee": "EVL"},
        ),
        # Without an amount the words decide.
        (
            {"label": "Zählerstand zum Lieferbeginn mitteilen", "kind": "deadline"},
            {"label": "Zählerstand mitteilen", "kind": "deadline"},
        ),
        # Without a day the number does.
        (
            {"label": "Pay", "due": None, "amount_cents": 30000, "payment_reference": "20090013"},
            {"label": "Pay the bill", "due": None, "amount_cents": 30000, "payment_reference": "Rechnung 20090013"},
        ),
    ],
)
def test_the_same_task(db_session: Session, one: dict, other: dict) -> None:
    _fact(db_session, **one)
    _fact(db_session, **other)
    assert _tasks(db_session) == 1


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ({"label": "Rate", "amount_cents": 14700}, {"label": "Rate", "amount_cents": 10300}),
        ({"label": "Rate", "amount_cents": 100}, {"label": "Rate", "amount_cents": 100, "currency": "USD"}),
        ({"label": "Rate", "amount_cents": 100}, {"label": "Rate", "amount_cents": 100, "sender": "Bank"}),
        ({"label": "Rate", "amount_cents": 100}, {"label": "Rate", "amount_cents": 100, "owner": "bob"}),
        ({"label": "Rate", "amount_cents": 100}, {"label": "Rate", "amount_cents": 100, "due": TODAY}),
        # Two flats, two accounts.
        (
            {"label": "Rate", "amount_cents": 100, "payment_reference": "Konto 30071425"},
            {"label": "Rate", "amount_cents": 100, "payment_reference": "Konto 30070862"},
        ),
        (
            {"label": "Rent", "amount_cents": 100, "payment_reference": "RF79 4020 8026 206"},
            {"label": "Rent", "amount_cents": 100, "payment_reference": "RF79 4022 8754 815"},
        ),
        # This month's and last month's bill: a day in the reference is no number.
        (
            {"label": "Pay", "due": None, "amount_cents": 795, "payment_reference": "1 vom 01.02.2026"},
            {"label": "Pay", "due": None, "amount_cents": 795, "payment_reference": "2 vom 01.02.2026"},
        ),
        ({"label": "Pay", "due": None, "amount_cents": 795}, {"label": "Pay", "due": None, "amount_cents": 795}),
        ({"label": "Send the form", "kind": "deadline"}, {"label": "Report the reading", "kind": "deadline"}),
        ({"label": "Rate", "sender": None, "amount_cents": 5}, {"label": "Rate", "sender": None, "amount_cents": 5}),
    ],
)
def test_two_tasks(db_session: Session, one: dict, other: dict) -> None:
    _fact(db_session, **one)
    _fact(db_session, **other)
    assert _tasks(db_session) == 2


def test_two_things_in_one_letter_and_two_contracts_stay_apart(db_session: Session) -> None:
    first = _fact(db_session, "First flat", amount_cents=100)
    file = db_session.get(FileRecord, first.file_id)
    _fact(db_session, "Second flat", amount_cents=100, file=file)
    assert _tasks(db_session) == 2
    ends = [_fact(db_session, "The policy ends", kind="contract_end") for _ in range(2)]
    for fact in ends:
        contract = Contract(owner_id="alice", provider="S", provider_key="s", status="active")
        db_session.add(contract)
        db_session.flush()
        db_session.add(ContractDocument(contract_id=contract.id, file_id=fact.file_id))
    db_session.commit()
    assert _tasks(db_session) == 4


@pytest.fixture
def anna(client, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"alice": "Alice"}, admin="alice")


@pytest.mark.usefixtures("signed_in")
def test_page_and_start_page_count_the_same(client, db_session: Session) -> None:
    late = TODAY - dt.timedelta(days=3)
    for _ in range(3):
        _fact(db_session, "Meter reading", kind="deadline")
    _fact(db_session, "Late bill", late, amount_cents=1)
    _fact(db_session, "The policy ended", late, kind="contract_end")
    _fact(db_session, "Concert", late, kind="appointment")
    _fact(db_session, "Next year", TODAY + dt.timedelta(days=400), amount_cents=2)
    _fact(db_session, "Old bill", None, amount_cents=3)
    body = client.get("/api/facts").json()
    counts = {group["key"]: group["count"] for group in body["groups"]}
    assert counts == {"overdue": 1, "this_week": 1, "later": 1, "undated": 1, "info": 2}
    assert body["total"] == 6
    assert [len(item["also_in"]) for item in body["items"]] == [0, 2, 0, 0, 0, 0]
    assert body["items"][1]["also_in"][0]["title"].startswith("Letter ")
    second = client.get("/api/facts", params={"limit": 1, "offset": 1}).json()
    assert (second["total"], second["groups"][0]["count"]) == (6, 1)


def _letter_fact(db: Session, label: str, due: dt.date | None, **fields) -> DocumentFact:
    details = json.dumps({"correspondent": "Stadtwerke"})
    letter = make_letter(db, "alice", f"Letter about {label}", "sonntag", ai_metadata=details)
    return _fact(db, label, due, file=db.get(FileRecord, letter), **fields)


def _due_now(db: Session) -> None:
    for _ in range(3):
        _letter_fact(db, "Meter reading", SOON, kind="deadline")
    _letter_fact(db, "Late bill", TODAY - dt.timedelta(days=3), amount_cents=1)
    _letter_fact(db, "The policy ended", TODAY - dt.timedelta(days=3), kind="contract_end")
    _letter_fact(db, "Next year", TODAY + dt.timedelta(days=400), amount_cents=2)


@pytest.mark.integration
def test_the_card_on_the_start_page_says_what_the_page_shows(client, db_session: Session, anna: None) -> None:
    _due_now(db_session)
    ai.produce_due_facts(db_session, TODAY)
    said = "1 overdue · 1 in the next 7 days"
    with signed_in_as(client, "alice"):
        start = client.get("/api/mobile/start", headers={"Accept-Language": "en"}).json()
        html = client.get("/", headers={"Accept-Language": "en"}).text
    card = next(card for card in start["cards"] if card["key"] == "fact_due")
    assert (card["title"], card["more"], card["count"]) == (said, 0, 0)
    assert start["open_total"] == 2
    assert said in html and 'href="/upcoming"' in html


@pytest.mark.integration
def test_what_is_not_due_is_folded_away(client, db_session: Session, anna: None) -> None:
    _due_now(db_session)
    with launch_browser() as browser, signed_in_as(client, "alice"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(address + "/upcoming")
        assert page.locator("#due li:visible strong").all_inner_texts() == ["Late bill", "Meter reading"]
        assert page.locator('[data-group="this_week"] [data-count]').inner_text() == "1"
        page.get_by_text("In 3 letters").click()
        assert page.locator(".also a:visible").count() == 3
        page.locator('[data-group="later"] summary').first.click()
        assert page.get_by_text("Next year", exact=True).is_visible()
        page.get_by_role("button", name="Paid: Next year").click()
        assert not page.locator('[data-group="later"]').is_visible()
        page.get_by_role("button", name="Undo").click()
        assert page.locator('[data-group="later"] [data-count]').inner_text() == "1"
        page.get_by_role("button", name="Done: Meter reading").click()
        page.locator('a[href="/upcoming?status=done"]').click()
        page.wait_for_url("**status=done")
    db_session.expire_all()
    done = db_session.query(DocumentFact).filter_by(status="done").all()
    assert [fact.label for fact in done] == ["Meter reading"] * 3


@pytest.mark.usefixtures("signed_in")
def test_done_and_open_again_count_for_every_letter(client, db_session: Session) -> None:
    facts = [_fact(db_session, "Bill", amount_cents=100) for _ in range(3)]
    other = _fact(db_session, "Bill", amount_cents=200)
    ids = [fact.id for fact in facts]

    def states() -> set[str]:
        db_session.expire_all()
        return {db_session.get(DocumentFact, one).status for one in ids}

    assert client.patch(f"/api/facts/{ids[0]}", json={"status": "done"}).status_code == 200
    assert states() == {"done"} and db_session.get(DocumentFact, other.id).status == "open"
    assert client.get("/api/facts", params={"status": "done"}).json()["total"] == 1
    client.patch(f"/api/facts/{ids[1]}", json={"status": "open"})
    assert states() == {"open"}
    client.patch(f"/api/facts/{ids[1]}", json={"label": "Mine"})
    assert {db_session.get(DocumentFact, one).label for one in ids} == {"Bill", "Mine"}


def test_somebody_else_only_settles_the_letter_they_may_edit(db_session: Session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    fact = _fact(db_session, "Bill", amount_cents=100)
    assert same_tasks.may_change_twins(fact, "alice")
    assert not same_tasks.may_change_twins(fact, "bob") and not same_tasks.may_change_twins(fact, None)


@pytest.mark.usefixtures("signed_in")
def test_an_editor_does_not_touch_the_owners_other_letters(client, db_session: Session, monkeypatch) -> None:
    shared, other = (_fact(db_session, "Bill", amount_cents=100) for _ in range(2))
    record = db_session.get(FileRecord, shared.file_id)
    monkeypatch.setattr("app.api.facts._file", lambda request, db, file_id, role: record)
    monkeypatch.setattr("app.api.facts.get_current_owner_id", lambda request: "bob")
    assert client.patch(f"/api/facts/{shared.id}", json={"status": "done"}).status_code == 200
    db_session.expire_all()
    assert db_session.get(DocumentFact, shared.id).status == "done"
    assert db_session.get(DocumentFact, other.id).status == "open"


def test_one_question_per_task_and_none_about_the_end_of_a_contract(db_session: Session) -> None:
    facts = [_fact(db_session, "Bill", amount_cents=100) for _ in range(2)]
    end = _fact(db_session, "The policy ends", kind="contract_end")
    for fact in [*facts, end]:  # as asked before
        ai.produce_fact_due(db_session, fact, db_session.get(FileRecord, fact.file_id))
    db_session.commit()
    assert ai.produce_due_facts(db_session, TODAY) == 1
    items = db_session.query(AttentionItem).filter_by(kind=KIND_FACT_DUE, state="open").all()
    assert [ai.context_of(item)["fact_id"] for item in items] == [facts[1].id]
    ai.answer_question(db_session, items[0].id, "done", "alice", "web")
    assert {fact.status for fact in facts} == {"done"} and end.status == "open"
    assert ai.undo_answer(db_session, items[0], "alice")
    assert {fact.status for fact in facts} == {"open"}


def test_one_reminder_per_task(db_session: Session) -> None:
    facts = [_fact(db_session, "Bill", TODAY, amount_cents=100) for _ in range(2)]
    assert [item.fact.id for item in collect(db_session, TODAY)["alice"]] == [facts[1].id]
    facts[0].reminded_due = dt.datetime.now(dt.timezone.utc)  # the other letter arrived after the reminder
    db_session.commit()
    assert collect(db_session, TODAY) == {}
    assert len(collect(db_session, TODAY, again=True)["alice"]) == 1


def test_trashed_letters_are_no_twins(db_session: Session) -> None:
    fact, other = (_fact(db_session, "Bill", amount_cents=100) for _ in range(2))
    assert twins(db_session, fact) == [other]
    db_session.get(FileRecord, other.file_id).deleted_at = dt.datetime.now(dt.timezone.utc)
    db_session.commit()
    assert twins(db_session, fact) == []


def test_only_open_work_can_be_overdue() -> None:
    late = TODAY - dt.timedelta(days=1)
    assert group_for(late, TODAY, "payment_due") == "overdue"
    assert group_for(late, TODAY, "contract_end") == group_for(SOON, TODAY, "price_change") == "info"
    assert group_for(late, TODAY, "appointment") == "info" and group_for(SOON, TODAY, "appointment") == "this_week"
