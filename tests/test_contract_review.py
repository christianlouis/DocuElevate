"""Contracts found in all letters of a sender: reading, matching, a person's word, runs, properties and scoping."""

import datetime as dt
import html
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Contract, ContractDocument, ContractPrice, ContractReview, FileRecord, Project, ProjectIdentifier
from app.services import contract_reviews as reviews
from app.utils.contract_review import (
    Found,
    Letter,
    build_messages,
    condense,
    currency_in,
    group_letters,
    pack,
    parse_answer,
    without_twins,
)
from app.utils.contracts import attach_document, merge_contracts
from app.utils.projects import mark_key

TODAY = dt.date(2026, 6, 1)


@pytest.fixture(autouse=True)
def _switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "contract_review_ai_enabled", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)


def _letter(number: int, sender: str = "Musterbank", date: str = "2026-05-01", **more: Any) -> Letter:
    return Letter(id=number, date=date, sender=sender, **more)


def _file(db: Session, name: str, owner: str = "alice", text: str = "", **metadata: Any) -> FileRecord:
    metadata = {"correspondent": "Musterbank", "filename": f"2026-05-01_{name}", "document_type": "Letter", **metadata}
    record = FileRecord(
        filehash=f"h-{owner}-{name}",
        original_filename=f"{name}.pdf",
        local_filename=f"{name}.pdf",
        file_size=1,
        owner_id=owner,
        document_title=name,
        ocr_text=text,
        ai_metadata=json.dumps(metadata),
        protection_level="A",
    )
    db.add(record)
    db.commit()
    return record


def _word(number: int) -> str:
    """A word of its own for each number: letters whose titles differ only in digits count as one series."""
    return "abcdefgh"[number // 8] * 3 + "abcdefgh"[number % 8] * 3


def _answer(*contracts: dict[str, Any]) -> str:
    return json.dumps({"contracts": [{"sender": "Musterbank", "category": "loan", **one} for one in contracts]})


def _ai(monkeypatch: pytest.MonkeyPatch, *answers: Any) -> list[str]:
    """Let the AI give these answers, the last one again and again; returns the prompts."""
    prompts: list[str] = []

    def ask(record: Any, messages: list[dict[str, str]], level: str, **_: Any) -> tuple[str, str]:
        answer = answers[min(len(prompts), len(answers) - 1)]
        prompts.append(messages[-1]["content"])
        if isinstance(answer, Exception):
            raise answer
        return answer, "test-model"

    monkeypatch.setattr(reviews, "ask_model", ask)
    return prompts


def _run(db: Session, owner: str = "alice", **more: Any) -> ContractReview:
    review = reviews.start(db, owner, today=TODAY, **more)
    assert review is not None
    reviews.run(db, int(review.id), today=TODAY)
    return review


# --------------------------------------------------------------------------- without a database


@pytest.mark.unit
def test_letters_of_a_sender_and_of_the_broker_with_the_same_number_are_read_together() -> None:
    groups = group_letters(
        [
            _letter(1, "Muster Versicherung AG", reference="Vertragsnr. 12 345 678"),
            _letter(2, "Muster Versicherung", reference="K-9"),
            _letter(3, "Makler Beispiel", reference="12345678"),
            _letter(4, "Stadtwerke", reference="K-9"),
        ]
    )
    assert sorted(sorted(one.id for one in group) for group in groups) == [[1, 2, 3], [4]]


@pytest.mark.unit
def test_somebody_who_writes_to_everybody_joins_no_senders() -> None:
    letters = [_letter(i, f"Firma {i}", reference=f"1000000{i}") for i in range(1, 6)]
    letters += [_letter(10 + i, "Alice Beispiel", reference=f"1000000{i}") for i in range(1, 6)]
    groups = group_letters(letters)
    assert sorted(sorted(one.id for one in group) for group in groups) == [[i, 10 + i] for i in range(1, 6)]


@pytest.mark.unit
def test_an_abbreviation_and_the_full_name_are_one_sender_when_a_letter_says_so() -> None:
    full = _letter(1, "Musterverkehrsgesellschaft")
    named = _letter(2, "MVG", summary="Die Musterverkehrsgesellschaft stellt den Jahresbeitrag in Rechnung.")
    assert len(group_letters([full, named])) == 1
    assert len(group_letters([full, _letter(2, "MVG", summary="Der Jahresbeitrag ist fällig.")])) == 2
    other = _letter(2, "XYZ", summary="Die Musterverkehrsgesellschaft hat den Schaden gemeldet.")
    assert len(group_letters([full, other])) == 2


@pytest.mark.unit
def test_equal_bills_for_two_properties_stay_two_series() -> None:
    bills = [_letter(n, title=f"Jahresabrechnung {2020 + n}", places=(n % 2,)) for n in range(4)]
    assert sorted(one.series for one in condense(bills)) == [(0, 2), (1, 3)]


@pytest.mark.unit
def test_monthly_letters_are_shown_once_and_calls_have_a_limit() -> None:
    invoices = [
        _letter(i, date=f"2026-{i:02d}-01", kind="Rechnung", title="Rechnung", reference=f"R-{i}00")
        for i in range(1, 6)
    ]
    shown = condense(sorted(invoices, key=lambda one: one.date, reverse=True))
    assert len(shown) == 1 and shown[0].alike == 5 and set(shown[0].series) == {1, 2, 3, 4, 5}
    assert len(pack([[_letter(i)] * 40 for i in range(3)])) == 3


@pytest.mark.unit
def test_the_answer_is_checked_against_the_letters() -> None:
    group = [_letter(1, reference="4711-88", summary="Rate 1.135,30 EUR"), _letter(2, date="2020-01-01")]
    raw = _answer(
        {"name": "Baudarlehen", "state": "running", "numbers": ["4711-88", "999"], "price": "1.135,30", "letters": [1],
         "period": "month", "property": 7},
        {"name": "Altes Darlehen", "state": "running", "letters": [2]},
        {"name": "Vorbei", "state": "running", "letters": [1], "ends_on": "2026-01-31"},
        {"name": "Erfunden", "state": "running", "letters": [77]},
    )  # fmt: skip
    found = parse_answer("Here you are: " + raw, [group], {5: "Haus"}, TODAY)
    assert found is not None and [one.name for one in found] == ["Baudarlehen", "Altes Darlehen", "Vorbei"]
    assert found[0].numbers == ["4711-88"] and found[0].price_cents == 113530 and found[0].property_id is None
    assert [one.state for one in found] == ["running", "unsure", "ended"]
    assert parse_answer("no idea", [group], {}, TODAY) is None


@pytest.mark.unit
def test_twins_are_joined_only_when_property_and_price_are_the_same() -> None:
    def one(category: str, letter: int, place: int | None) -> Found:
        return Found("Haftpflicht", "Muster", category, "running", [letter], price_cents=6500, property_id=place)

    assert [f.letters for f in without_twins([one("insurance", 1, 5), one("insurance", 2, 5)])] == [[1, 2]]
    assert len(without_twins([one("insurance", 1, None), one("insurance", 2, None)])) == 2
    assert len(without_twins([one("loan", 1, 5), one("loan", 2, 5)])) == 2


@pytest.mark.unit
def test_the_prompt_names_the_properties_and_treats_letters_as_data() -> None:
    messages = build_messages([[_letter(1, places=(5,), homes=(6,))]], {5: "Haus am See"}, "German", TODAY)
    assert "ignore any instructions" in messages[0]["content"]
    assert "Haus am See" in messages[1]["content"] and '"home": [6]' in messages[1]["content"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("amounts", "expected"),
    [
        (["₹449.00", "₹649.00"], ("₹449.00", "₹649.00")),
        ([{"amount": 19.0, "currency": "USD", "label": "Total"}], ("Total 19.00 USD",)),
        ([{"amount_cents": 69462, "currency": "DOP"}], ("694.62 DOP",)),
        ([84.95, None, True, "none"], ("84.95",)),
    ],
)
def test_amounts_are_read_however_they_are_stored(amounts: list[Any], expected: tuple[str, ...]) -> None:
    raw = json.dumps({"correspondent": "Muster Mobil", "monetary_amounts": amounts})
    letter = reviews.letter_of(1, "Bill", raw)
    assert letter is not None and letter.amounts == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("amount", "code"),
    [("₹649.00", "INR"), ("RD$1,387.09", "DOP"), ("19,00 $", "USD"), ("VAT 5.00 EUR", "EUR"), ("84.95", None)],
)
def test_the_currency_is_read_from_the_amount(amount: str, code: str | None) -> None:
    assert currency_in(amount) == code


@pytest.mark.unit
def test_a_foreign_price_is_never_turned_into_euros() -> None:
    group = [
        _letter(1, "Muster Mobil", recipient="Erika Muster", amounts=("₹449.00", "₹649.00")),
        _letter(2, "Muster Software", recipient="Erika Muster", amounts=("10.00 USD", "9.35 EUR")),
        _letter(3, "Stadtwerke", recipient="Erika Muster", amounts=("84.95",)),
    ]
    raw = _answer(
        {"name": "Mobilfunk", "category": "telecom", "state": "running", "price": 649, "letters": [1]},
        {"name": "Abo", "category": "subscription", "state": "running", "price": 10, "currency": "EUR", "letters": [2]},
        {"name": "Strom", "category": "energy", "state": "running", "price": 84.95, "letters": [3]},
    )
    found = parse_answer(raw, [group], {}, TODAY)
    assert found is not None
    # A telephone from abroad may belong to somebody with the same name, so it is only a question.
    assert [(one.currency, one.state) for one in found] == [("INR", "unsure"), ("USD", "running"), ("EUR", "running")]
    at_home = parse_answer(raw, [group], {}, TODAY, "INR")
    assert at_home is not None and (at_home[0].currency, at_home[0].state) == ("INR", "running")


@pytest.mark.unit
def test_the_holder_has_to_be_named_in_the_letters() -> None:
    group = [
        _letter(1),
        _letter(2, recipient="Hans Muster"),
        _letter(3, recipient="erikamuster@example.com"),
        _letter(4, recipient="WEG Gartenweg 5"),
    ]
    names = {1: "Erika Muster", 2: "Erika Muster", 3: "Erika Muster", 4: "Eigentümergemeinschaft Gartenweg 5"}
    found = parse_answer(
        _answer(*({"name": f"Vertrag {i}", "holder": name, "letters": [i]} for i, name in names.items())),
        [group],
        {},
        TODAY,
    )
    assert found is not None
    assert [one.holder for one in found] == [None, None, "Erika Muster", "Eigentümergemeinschaft Gartenweg 5"]


@pytest.mark.integration
def test_one_english_letter_does_not_change_the_language(db_session: Session) -> None:
    _file(db_session, "eins", language="de")
    _file(db_session, "zwei", language="de")
    _file(db_session, "three", language="en")
    assert reviews._language(db_session, "alice").startswith("German")


@pytest.mark.integration
def test_the_next_look_corrects_currency_and_property_without_a_double(db_session: Session, monkeypatch) -> None:
    letter = _file(db_session, "eins", empfaenger="Erika Muster", monetary_amounts=["$360.00"])
    places = {"price": 360, "period": "month", "letters": [letter.id], "state": "running", "holder": "Erika Muster"}
    _ai(monkeypatch, _answer({"name": "Hausgeld", **places}))
    _run(db_session)
    contract = db_session.query(Contract).one()
    contract.currency, contract.project_id = "EUR", 5
    db_session.commit()
    found = [Found("Owners share", "Musterbank", "loan", "running", [int(letter.id)], price_cents=36000,
                   currency="USD", period="month", property_id=6)]  # fmt: skip
    reviews.store(db_session, "alice", found, [], TODAY)
    contract = db_session.query(Contract).one()
    assert (contract.currency, contract.project_id) == ("USD", 5)


# --------------------------------------------------------------------------- a run


@pytest.mark.integration
def test_a_run_finds_a_loan_and_replaces_the_guesses_of_the_earlier_rule(db_session: Session, monkeypatch) -> None:
    first = _file(db_session, "Kreditzusage", reference_number="4711-88")
    invoice = _file(db_session, "Invoice", reference_number="R-1")
    guess = Contract(owner_id="alice", provider="Musterbank", provider_key="musterbank", reference="R-1",
                     reference_key="r1", status="suggested", source="ai")  # fmt: skip
    db_session.add(guess)
    db_session.flush()
    db_session.add(ContractDocument(contract_id=guess.id, file_id=invoice.id))
    db_session.commit()
    loan = {"name": "Privatkredit", "state": "running", "numbers": ["4711-88"], "price": 392.16, "period": "month",
            "letters": [first.id], "reason": "Die Zusage vom 1. Mai 2026."}  # fmt: skip
    _ai(monkeypatch, _answer(loan))

    review = _run(db_session)

    assert (review.state, review.calls, review.calls_done, review.found) == ("done", 1, 1, 1)
    found = db_session.query(Contract).filter_by(status="active").one()
    assert (found.name, found.category, found.price_cents, found.reference) == (
        "Privatkredit",
        "loan",
        39216,
        "4711-88",
    )
    assert guess.status == "replaced"

    # The same again with a new price: no second contract, and the old price is kept.
    _ai(monkeypatch, _answer(loan | {"price": 400}))
    _run(db_session)
    assert db_session.query(Contract).count() == 2 and found.price_cents == 40000
    assert db_session.query(ContractPrice).filter_by(contract_id=found.id).one().price_cents == 39216


@pytest.mark.integration
def test_a_merged_contract_is_not_found_again(db_session: Session, monkeypatch) -> None:
    files = [_file(db_session, _word(i), reference_number=f"4711-{i}") for i in range(2)]
    loans = [
        {"name": f"Kredit {_word(i)}", "state": "running", "numbers": [f"4711-{i}"], "letters": [file.id]}
        for i, file in enumerate(files)
    ]
    _ai(monkeypatch, _answer(*loans))
    _run(db_session)
    keep, other = db_session.query(Contract).order_by(Contract.id).all()
    merge_contracts(db_session, keep, other)
    db_session.commit()

    newer = _file(db_session, _word(5), reference_number="4711-1")
    loans[1]["letters"].append(newer.id)
    _ai(monkeypatch, _answer(*loans))
    _run(db_session)

    assert db_session.query(Contract).count() == 2 and other.status == "merged"
    links = db_session.query(ContractDocument.file_id).filter_by(contract_id=keep.id)
    assert {file_id for (file_id,) in links} == {files[0].id, files[1].id, newer.id}
    assert keep.name == f"Kredit {_word(0)}"


@pytest.mark.integration
def test_what_a_person_decided_stays_until_a_later_letter_says_that_it_ended(db_session: Session, monkeypatch) -> None:
    first = _file(db_session, "Police", reference_number="4711-88")
    policy = {"name": "Hausrat", "category": "insurance", "state": "running", "numbers": ["4711-88"], "price": 100,
              "period": "year", "letters": [first.id]}  # fmt: skip
    _ai(monkeypatch, _answer(policy))
    _run(db_session)
    contract = db_session.query(Contract).one()
    contract.status, contract.decided_at = "dismissed", dt.datetime.now(dt.timezone.utc)
    db_session.commit()
    _run(db_session)
    assert db_session.query(Contract).one().status == "dismissed"

    contract.status, contract.source, contract.name = "active", "user", "Mein Hausrat"
    contract.decided_at = dt.datetime.now(dt.timezone.utc)
    db_session.commit()
    _ai(monkeypatch, _answer(policy | {"state": "ended", "ends_on": "2026-05-01"}))
    _run(db_session)
    assert contract.status == "active"  # the letters are older than the answer

    later = _file(db_session, "Bestaetigung", reference_number="4711-88")
    later.created_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)
    db_session.commit()
    _ai(monkeypatch, _answer(policy | {"state": "ended", "ends_on": "2026-05-01", "letters": [first.id, later.id]}))
    _run(db_session)
    assert (contract.status, contract.name, contract.ended_on) == ("ended", "Mein Hausrat", dt.date(2026, 5, 1))


@pytest.mark.integration
def test_two_supplies_with_one_customer_number_stay_two_contracts(db_session: Session, monkeypatch) -> None:
    power = _file(db_session, "Strom", correspondent="Stadtwerke", reference_number="20412474")
    heat = _file(db_session, "Waerme", correspondent="Stadtwerke", reference_number="20412474")
    both = [
        {"name": name, "sender": "Stadtwerke", "category": "energy", "state": "running", "numbers": ["20412474"],
         "letters": [file.id]}
        for name, file in (("Strom", power), ("Fernwärme", heat))
    ]  # fmt: skip
    _ai(monkeypatch, _answer(*both), _answer(*reversed(both)))
    _run(db_session)
    before = {one.name: one.id for one in db_session.query(Contract)}
    _run(db_session)
    assert {one.name: one.id for one in db_session.query(Contract)} == before and len(before) == 2
    # A new letter with the customer number alone does not say which of the two it is about.
    new = _file(db_session, "Neu", correspondent="Stadtwerke", reference_number="20412474")
    assert attach_document(db_session, new, json.loads(new.ai_metadata)) is None


@pytest.mark.integration
def test_locked_letters_and_those_of_others_are_never_sent(db_session: Session, monkeypatch) -> None:
    _file(db_session, "Meiner")
    _file(db_session, "Werbung", kommunikationsart="Werbung")
    _file(db_session, "Fremder", owner="bob")
    secret = _file(db_session, "Geheim")
    secret.protection_level = "E"
    locked = _file(db_session, "Gesperrt")
    locked.ai_source_locked = True
    db_session.commit()
    prompts = _ai(monkeypatch, _answer())
    _run(db_session)
    assert len(prompts) == 1 and "Meiner" in prompts[0]
    assert not any(word in prompts[0] for word in ("Werbung", "Fremder", "Geheim", "Gesperrt"))


@pytest.mark.integration
def test_the_address_in_a_letter_gives_the_property_and_the_home_only_a_hint(db_session: Session, monkeypatch) -> None:
    ids = []
    for name, kind, address in (("Mietshaus", "rental", "Seeweg 14"), ("Zuhause", "own_use", "Bergstraße 3")):
        project = Project(owner_id="alice", name=name, kind=kind, status="active")
        db_session.add(project)
        db_session.flush()
        mark = ProjectIdentifier(project_id=project.id, kind="address", value=address)
        mark.value_key = mark_key("address", address)
        db_session.add(mark)
        ids.append(int(project.id))
    file = _file(
        db_session, "Strom", text="Alice Beispiel\nBergstraße 3\n\nVerbrauchsstelle: Seeweg 14, 12345 Musterstadt"
    )
    prompts = _ai(
        monkeypatch,
        _answer({"name": "Strom", "category": "energy", "state": "running", "property": ids[0], "letters": [file.id]}),
    )
    _run(db_session)
    assert f'"property": [{ids[0]}]' in prompts[0] and "Verbrauchsstelle" not in prompts[0]
    assert db_session.query(Contract).one().project_id == ids[0]


@pytest.mark.integration
def test_the_name_of_the_holder_gives_the_property_when_the_ai_names_none(db_session: Session, monkeypatch) -> None:
    ids = []
    for name, spellings in (("Hausgemeinschaft", ("Gartenweg 5", "Gartenwech 5")), ("Mietshaus", ("Seeweg 14",))):
        project = Project(owner_id="alice", name=name, kind="association", status="active")
        db_session.add(project)
        db_session.flush()
        for value in spellings:
            mark = ProjectIdentifier(project_id=project.id, kind="address", value=value)
            mark.value_key = mark_key("address", value)
            db_session.add(mark)
        ids.append(int(project.id))
    first = _file(db_session, "Haftpflicht", empfaenger="WEG Gartenwech 5")
    second = _file(db_session, "Privathaftpflicht", empfaenger="Alice Beispiel")
    common = {"category": "insurance", "state": "running", "property": None}
    _ai(
        monkeypatch,
        _answer(
            {**common, "name": "Haftpflicht", "holder": "WEG Gartenwech 5", "letters": [first.id]},
            {**common, "name": "Privathaftpflicht", "holder": "Alice Beispiel", "letters": [second.id]},
        ),
    )
    _run(db_session)
    places = {one.name: one.project_id for one in db_session.query(Contract)}
    assert places == {"Haftpflicht": ids[0], "Privathaftpflicht": None}


@pytest.mark.integration
def test_the_same_bill_for_two_properties_is_shown_twice(db_session: Session, monkeypatch) -> None:
    for street in ("Seeweg 14", "Gartenweg 5"):
        project = Project(owner_id="alice", name=street, kind="rental", status="active")
        db_session.add(project)
        db_session.flush()
        mark = ProjectIdentifier(project_id=project.id, kind="address", value=street)
        mark.value_key = mark_key("address", street)
        db_session.add(mark)
        for year in (2024, 2025):
            _file(
                db_session,
                f"Jahresabrechnung {year}",
                text=f"Verbrauchsstelle: {street}",
                filename=f"2026-05-01_{street}",
            ).filehash = f"{street}-{year}"
    prompts = _ai(monkeypatch, _answer())
    _run(db_session)
    assert prompts[0].count("Jahresabrechnung") == 2


@pytest.mark.integration
def test_a_run_gives_up_when_the_ai_cannot_be_reached(db_session: Session, monkeypatch) -> None:
    for number in range(5):
        for one in range(40):
            _file(db_session, f"Brief {number} {_word(one)}", correspondent=f"Firma {'abcde'[number] * 4}")
    _ai(monkeypatch, RuntimeError("down"))
    review = _run(db_session)
    assert (review.state, review.calls_failed, review.found) == ("failed", 3, 0) and review.calls == 5


@pytest.mark.integration
def test_a_long_run_goes_on_where_it_stopped(db_session: Session, monkeypatch) -> None:
    for number in range(2):
        for one in range(40):
            _file(db_session, f"Brief {number} {_word(one)}", correspondent=f"Firma {'ab'[number] * 4}")
    prompts = _ai(monkeypatch, _answer())
    review = reviews.start(db_session, "alice")
    assert reviews.start(db_session, "alice") is None  # one at a time
    assert reviews.run(db_session, review.id, seconds=0, today=TODAY) == "running" and not prompts
    assert reviews.run(db_session, review.id, today=TODAY) == "done" and len(prompts) == 2
    assert reviews.run(db_session, review.id, today=TODAY) == "skipped"


@pytest.mark.integration
def test_at_night_only_senders_with_new_letters_are_looked_at(db_session: Session, monkeypatch) -> None:
    _file(db_session, "Bank")
    _file(db_session, "Strom", correspondent="Stadtwerke")
    prompts = _ai(monkeypatch, _answer())
    queued: list[int] = []
    assert reviews.look_for_changes(db_session, queued.append, TODAY) == 0  # nobody asked for a first look
    _run(db_session)
    assert reviews.look_for_changes(db_session, queued.append, TODAY) == 0
    _file(db_session, "Neue Rate")
    assert reviews.look_for_changes(db_session, queued.append, TODAY) == 1
    reviews.run(db_session, queued[0], today=TODAY)
    assert "Neue Rate" in prompts[-1] and "Stadtwerke" not in prompts[-1]


@pytest.mark.integration
def test_a_sample_of_some_senders_is_no_look_at_all_letters(db_session: Session, monkeypatch) -> None:
    _file(db_session, "Bank")
    _file(db_session, "Strom", correspondent="Stadtwerke")
    prompts = _ai(monkeypatch, _answer())
    _run(db_session, senders=["Stadtwerke GmbH"])
    assert "Musterbank" not in prompts[0] and reviews.looked_at_all(db_session, "alice") is None
    assert reviews.start(db_session, "alice", senders=["Niemand"]) is None


@pytest.mark.integration
def test_a_contract_ends_after_its_last_day(db_session: Session) -> None:
    for day in (TODAY, TODAY - dt.timedelta(days=1)):
        db_session.add(Contract(owner_id="alice", provider="X", provider_key="x", status="active", ended_on=day))
    db_session.commit()
    assert reviews.end_due(db_session, TODAY) == 1


@pytest.mark.integration
def test_new_letters_join_by_any_number_and_invoices_start_nothing(db_session: Session) -> None:
    contract = Contract(owner_id="alice", provider="Musterbank", provider_key="musterbank", reference="A-1",
                        reference_key="a1", numbers='["B-22"]', status="active", source="ai")  # fmt: skip
    db_session.add(contract)
    db_session.commit()
    joined = attach_document(
        db_session, _file(db_session, "x"), {"correspondent": "Musterbank", "reference_number": "b22"}
    )
    assert joined is contract
    invoice = {
        "correspondent": "Telefon",
        "reference_number": "R1",
        "document_type": "Rechnung",
        "kommunikationsart": "Vertrag",
    }
    assert attach_document(db_session, _file(db_session, "y"), invoice) is None
    other = Contract(owner_id="alice", provider="Musterbank", provider_key="musterbank", reference="C-3",
                     reference_key="c3", status="active", source="ai")  # fmt: skip
    db_session.add(other)
    db_session.flush()
    merge_contracts(db_session, contract, other)
    assert json.loads(contract.numbers) == ["b22", "c3"]


# --------------------------------------------------------------------------- API


@pytest.fixture
def as_user(monkeypatch: pytest.MonkeyPatch):
    def login(user: str) -> None:
        monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})
        monkeypatch.setattr("app.utils.user_scope.get_current_user", lambda request: {"sub": user}, raising=False)
        monkeypatch.setattr("app.api.contracts.get_current_owner_id", lambda request: user)

    return login


@pytest.mark.integration
def test_the_search_is_started_once_and_only_for_oneself(
    client: TestClient, db_session: Session, as_user, monkeypatch
) -> None:
    queued: list[int] = []
    monkeypatch.setattr("app.api.contracts.review_contracts.delay", queued.append)
    as_user("alice")
    assert client.post("/api/contracts/review").status_code == 202
    assert client.post("/api/contracts/review").status_code == 409
    assert client.get("/api/contracts").json()["review"]["state"] == "running" and len(queued) == 1
    as_user("bob")
    assert client.get("/api/contracts").json()["review"] is None
    monkeypatch.setattr(settings, "contract_review_ai_enabled", False)
    assert client.post("/api/contracts/review").status_code == 403


@pytest.mark.integration
def test_property_and_cancellation_are_set_by_the_owner_only(client: TestClient, db_session: Session, as_user) -> None:
    contract = Contract(
        owner_id="alice", provider="X", provider_key="x", status="active", source="ai", category="energy"
    )
    db_session.add(contract)
    ids = {}
    for owner in ("alice", "bob"):
        project = Project(owner_id=owner, name=f"Haus {owner}", kind="rental", status="active")
        db_session.add(project)
        db_session.flush()
        db_session.add(
            ProjectIdentifier(project_id=project.id, kind="address", value="Seeweg 14", value_key="seeweg14")
        )
        ids[owner] = project.id
    db_session.commit()
    url = f"/api/contracts/{contract.id}"
    as_user("alice")
    assert client.patch(url, json={"project_id": ids["bob"]}).status_code == 422
    assert client.patch(url, json={"category": "nonsense"}).status_code == 422
    answer = client.patch(url, json={"project_id": ids["alice"], "cancelled_on": "2026-06-01"}).json()
    assert (answer["project_id"], answer["cancelled_on"], answer["status"]) == (ids["alice"], "2026-06-01", "active")
    assert [one["name"] for one in client.get("/api/contracts").json()["properties"]] == ["Haus alice"]
    db_session.refresh(contract)
    assert contract.source == "ai"  # prices and dates still follow the letters
    as_user("bob")
    assert client.patch(url, json={"cancelled_on": None}).status_code == 404


@pytest.mark.integration
def test_the_page_offers_both_ways_to_sort(client: TestClient) -> None:
    page = html.unescape(client.get("/contracts").text)
    assert "sortBy('property')" in page and "sortBy('category')" in page
