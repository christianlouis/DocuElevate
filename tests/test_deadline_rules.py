"""Deadlines that start with the delivery are counted by rules, with their steps, or stay without a date (#1942)."""

import datetime as dt
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.config import settings
from app.models import DocumentFact, FileRecord
from app.tasks.extract_metadata_with_gpt import _store_facts
from app.utils import deadline_rules as rules
from app.utils.document_facts import parse_facts
from app.utils.extraction_evaluation import run_model
from app.utils.fact_backfill import build_facts_messages
from app.utils.metadata_prompt import DEADLINE_RULE, RELATIVE_DEADLINE, build_metadata_prompt
from tests.next_pages import open_page, signed_in
from tests.test_next_letter import browser, letter, multi_user, tribe  # noqa: F401 - fixtures

TODAY = dt.date(2026, 8, 1)
EVIDENCE = "Der Einspruch ist innerhalb eines Monats nach Bekanntgabe dieses Bescheids einzulegen."
TEXT = (
    "Finanzamt Musterstadt\nSteuernummer 123/456/78901\nMusterstadt, 21.07.2026\n\n"
    f"Bescheid für 2025 über Einkommensteuer\n\nRechtsbehelfsbelehrung: {EVIDENCE}"
)
META = {"absender": "Finanzamt Musterstadt", "title": "Einkommensteuerbescheid 2025", "filename": "2026-07-21_Bescheid"}
RULE = {"period": 1, "unit": "month"}


def _item(**extra):
    return {"kind": "deadline", "label": "Einspruch", "evidence": EVIDENCE, "due_date": None, "rule": RULE, **extra}


def _settled(item=None, meta=None, text=TEXT, today=TODAY):
    return parse_facts(rules.settle([item or _item()], {**META, **(meta or {})}, text, today))


@pytest.mark.parametrize(
    ("posted", "delivered", "ends"),
    [
        ("2026-07-15", "2026-07-20", "2026-08-20"),  # fourth day is a Sunday
        ("2026-07-21", "2026-07-27", "2026-08-27"),  # fourth day is a Saturday
        ("2026-07-06", "2026-07-10", "2026-08-10"),  # nothing moves
        ("2026-06-08", "2026-06-12", "2026-07-13"),  # the end is a Sunday
        ("2026-07-10", "2026-07-14", "2026-08-14"),  # nothing moves, over a weekend
        ("2027-01-27", "2027-02-01", "2027-03-01"),  # from a Sunday to the first of a month
        ("2027-01-25", "2027-01-29", "2027-03-01"),  # no 29 February, and the 28th is a Sunday
        ("2028-01-27", "2028-01-31", "2028-02-29"),  # leap year, last day of the month
        ("2028-01-25", "2028-01-31", "2028-02-29"),  # leap year, delivery moved from a Saturday
        ("2026-05-27", "2026-06-01", "2026-07-01"),  # delivery moved from a Sunday
        ("2026-08-27", "2026-08-31", "2026-09-30"),  # 31st in a month with 30 days
        ("2026-03-30", "2026-04-07", "2026-05-07"),  # Good Friday, Easter Sunday and Monday
        ("2026-04-27", "2026-05-04", "2026-06-04"),  # Labour Day, then a weekend; the end is Corpus Christi
        ("2025-12-22", "2025-12-29", "2026-01-29"),  # Christmas and a weekend
        ("2025-12-28", "2026-01-02", "2026-02-02"),  # New Year
        ("2026-04-10", "2026-04-14", "2026-05-15"),  # the end is Ascension Day
        ("2026-04-21", "2026-04-27", "2026-05-27"),  # Saturday, over Whit Monday
        ("2026-11-20", "2026-11-24", "2026-12-24"),  # Christmas Eve is a working day
        ("2026-11-21", "2026-11-25", "2026-12-28"),  # Christmas Day, Boxing Day, Sunday
        ("2026-08-30", "2026-09-03", "2026-10-05"),  # 3 October on a Saturday
        ("2024-12-31", "2025-01-03", "2025-02-03"),  # the last day with three days
        ("2025-01-02", "2025-01-06", "2025-02-06"),  # four days; Epiphany only in some states
    ],
)
def test_the_last_day_to_object(posted, delivered, ends):
    one = rules.tax_objection(dt.date.fromisoformat(posted))
    assert (one.delivered_on.isoformat(), one.ends_on.isoformat()) == (delivered, ends)


def test_the_holidays_of_a_year():
    year = [dt.date(2026, 1, 1) + dt.timedelta(days=n) for n in range(365)]
    assert [f"{day:%m-%d}" for day in year if day.weekday() < 5 and not rules.is_working_day(day)] == [
        "01-01", "04-03", "04-06", "05-01", "05-14", "05-25", "12-25",
    ]  # fmt: skip
    assert [f"{day:%m-%d}" for day in year if rules.regional_holiday(day)] == [
        "01-06", "03-08", "06-04", "08-08", "08-15", "09-20", "10-31", "11-01", "11-18",
    ]  # fmt: skip


def test_an_unknown_state_gives_the_earlier_date_and_names_the_states():
    keys = dict(rules.steps(rules.Basis(rules.TAX_OBJECTION, dt.date(2025, 1, 2)).dump()))
    assert keys["region"]["date"] == dt.date(2025, 1, 6)
    assert "Bayern" in keys["region"]["states"]


def test_the_rule_replaces_the_date_the_ai_worked_out():
    for due in (None, "2026-08-21"):
        (fact,) = _settled(_item(due_date=due))
        assert fact["due_date"] == dt.date(2026, 8, 27)
        assert rules.load(fact["basis"]) == rules.Basis(rules.TAX_OBJECTION, dt.date(2026, 7, 21))
    (fact,) = _settled(_item(rule=None, due_date="2026-08-21"))  # the model forgot the rule
    assert fact["due_date"] == dt.date(2026, 8, 27)


def test_a_date_printed_in_the_letter_stays():
    text = TEXT + " Die Frist endet am 24.08.2026."
    (fact,) = _settled(_item(due_date="2026-08-24"), text=text)
    assert (fact["due_date"], fact["basis"]) == (dt.date(2026, 8, 24), None)


@pytest.mark.parametrize(
    ("item", "meta", "text"),
    [
        ({"rule": {"period": 2, "unit": "week"}}, {}, TEXT),
        ({"rule": "a month"}, {}, TEXT),
        ({"rule": {"period": True, "unit": "month"}, "evidence": "Invented, one month"}, {}, TEXT),
        ({"evidence": "Einspruch innerhalb eines Monats nach Bekanntgabe, sagt niemand."}, {}, TEXT),
        ({}, {"absender": "Stadt Musterstadt"}, TEXT),
        ({}, {"absender": "Steuerberatung Beispiel"}, TEXT),
        ({}, {"title": "Mahnung"}, TEXT),
        ({}, {}, TEXT.replace("Bescheid für 2025", "Mit Postzustellungsurkunde\nBescheid für 2025")),
        ({}, {"filename": "Bescheid"}, TEXT),
        ({}, {"filename": "2026-07-22_Bescheid"}, TEXT),  # not the date in the letter
        ({"due_date": "2026-08-21"}, {"absender": "Jobcenter Musterstadt"}, TEXT),
    ],
)
def test_an_unknown_rule_never_gives_a_date(item, meta, text):
    (fact,) = _settled(_item(**item), meta, text)
    assert fact["due_date"] is None
    assert rules.steps(fact["basis"]) == [("unknown", {})]


def test_old_letters_get_no_entry_without_a_date():
    assert _settled(_item(rule={"period": 2, "unit": "week"}), today=dt.date(2026, 12, 1)) == []


def test_other_facts_are_left_alone():
    payment = {"kind": "payment_due", "due_date": "2026-08-21", "label": "x", "evidence": "nach Zugang"}
    plain = {"kind": "deadline", "due_date": "2026-08-21", "label": "x", "evidence": "bis Ende der Woche"}
    assert rules.settle([payment, plain, "junk"], META, TEXT, TODAY) == [payment, plain, "junk"]
    assert rules.settle("junk", META, TEXT) == "junk"


def test_the_ai_cannot_bring_its_own_basis():
    assert parse_facts([_item(basis={"rule": "tax_objection"})]) == []


def test_the_prompts_ask_for_rules_only_when_switched_on(monkeypatch):
    def prompts():
        return build_metadata_prompt("x"), build_facts_messages("x", None)[1]["content"]

    assert all(DEADLINE_RULE not in one for one in prompts())
    assert RELATIVE_DEADLINE in prompts()[0]
    monkeypatch.setattr(settings, "deadline_rules_enabled", True)
    assert all(DEADLINE_RULE in one and RELATIVE_DEADLINE not in one for one in prompts())


@pytest.mark.parametrize("on", [False, True])
def test_the_switch_decides_what_is_stored(db_session, monkeypatch, on):
    monkeypatch.setattr(settings, "deadline_rules_enabled", on)
    record = FileRecord(filehash="h", original_filename="b.pdf", local_filename="b.pdf", file_size=1, owner_id="anna")
    db_session.add(record)
    db_session.commit()
    file_id = record.id
    with patch("app.tasks.extract_metadata_with_gpt.SessionLocal", return_value=db_session):
        _store_facts(file_id, dict(META), [_item(due_date="2026-08-21")], TEXT)
    fact = db_session.query(DocumentFact).one()
    assert (fact.due_date, bool(fact.basis)) == ((dt.date(2026, 8, 27), True) if on else (dt.date(2026, 8, 21), False))


def test_the_evaluation_compares_both_ways():
    seen = []

    def chat(messages, model):
        seen.append((model, DEADLINE_RULE in messages[1]["content"]))
        return json.dumps({**META, "facts": [_item()]})

    gold = {"facts": [{"kind": "deadline", "due_date": "2026-08-21", "due_date_by_rule": "2026-08-27"}]}
    cases = [{"id": "a", "text": TEXT, "expected": gold}]
    (by_rule,) = run_model(chat, "m?deadline_rules=true&reasoning_effort=low", cases)
    (before,) = run_model(chat, "m", cases)
    assert seen == [("m?reasoning_effort=low", True), ("m", False)]
    assert by_rule["actual"]["facts"][0]["due_date"] == by_rule["expected"]["facts"][0]["due_date"] == "2026-08-27"
    assert before["expected"] == gold
    json.dumps([by_rule, before])  # the answers are saved


def _fact(db, file_id, due, basis):
    fact = DocumentFact(
        file_id=file_id, owner_id="anna", kind="deadline", label="Einspruch einlegen", due_date=due,
        evidence=EVIDENCE, basis=basis.dump(), status="open",
    )  # fmt: skip
    db.add(fact)
    db.commit()
    return fact.id


def test_the_page_of_the_letter_shows_the_steps(client, db_session, tribe, browser):  # noqa: F811
    posted = dt.date(2026, 7, 21)
    file_id = letter(db_session)
    _fact(db_session, file_id, rules.tax_objection(posted).ends_on, rules.Basis(rules.TAX_OBJECTION, posted))
    with signed_in(client, "zoe"):
        assert EVIDENCE not in client.get(f"/files/{file_id}").text
    with signed_in(client, "anna", language="de"):
        html = client.get(f"/files/{file_id}").text
    page = open_page(browser, html, viewport={"width": 390, "height": 1400})
    page.locator(".counted summary").click()
    shown = [step.inner_text() for step in page.locator(".counted li").all()]
    assert len(shown) == 4 and "21. Juli 2026" in shown[0] and "25. Juli 2026" in shown[1]
    assert shown[2].endswith("27. Juli 2026.") and shown[3].endswith("27. August 2026.")
    assert page.get_by_text("Prüf dieses Datum selbst").is_visible()
    assert page.locator(".counted blockquote").inner_text() == EVIDENCE


def test_a_deadline_without_a_date_says_why(client, db_session, tribe):  # noqa: F811
    file_id = letter(db_session)
    fact_id = _fact(db_session, file_id, None, rules.Basis(rules.UNKNOWN))
    with signed_in(client, "anna"):
        assert "cannot work it out for sure" in client.get(f"/files/{file_id}").text
        assert "Einspruch einlegen" in client.get("/upcoming").text
        answer = client.patch(f"/api/facts/{fact_id}", json={"due_date": "2026-09-01"})
        assert answer.json()["calculated"] is False
        assert "cannot work it out for sure" not in client.get(f"/files/{file_id}").text


def test_the_migration_goes_both_ways():
    path = Path(__file__).parents[1] / "migrations" / "versions" / "220_deadline_basis.py"
    spec = importlib.util.spec_from_file_location("m220", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE document_facts (id INTEGER PRIMARY KEY)"))
        module.op = Operations(MigrationContext.configure(connection))
        for step, there in ((module.upgrade, True), (module.upgrade, True), (module.downgrade, False)):
            step()
            assert ("basis" in {c["name"] for c in sa.inspect(connection).get_columns("document_facts")}) is there
