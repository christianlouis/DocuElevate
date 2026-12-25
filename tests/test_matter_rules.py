"""Rules for matters (#1935, #1936): the invented letters, one after the other, and the traps one by one."""

import json
from datetime import date
from pathlib import Path

import pytest

from app.utils.matter_rules import (
    Decision,
    Letter,
    decide,
    is_quiet,
    known_references,
    lasting_keys,
    lists_other_letters,
    looks_like_date,
    may_hint,
    references,
)

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "matters" / "ten_matters.json").read_text("utf-8"))
CASES = FIXTURE["matters"] + FIXTURE["traps"]


def _letter(row: dict, number: int, known: list[tuple[str, str]]) -> Letter:
    found = {r.key: r.kind for r in [*references(row["text"]), *known_references(row["text"], known)]}
    for key in lasting_keys(row["text"]):
        found.pop(key, None)
    amount = row.get("amount_cents")
    return Letter(
        id=number,
        counterparty=row["receiver"] if row.get("direction") == "out" else row["sender"],
        day=date.fromisoformat(row["date"]),
        kind=row["type"],
        amounts=frozenset({("EUR", amount)}) if amount else frozenset(),
        numbers=tuple(found.items()),
    )


@pytest.mark.unit
@pytest.mark.parametrize("case", CASES, ids=lambda case: f"{case['id']}")
def test_every_invented_letter_does_what_the_concept_says(case: dict) -> None:
    letters: dict[str, Letter] = {}
    owners: dict[str, str] = {}
    matters = 0
    for number, row in enumerate(case["letters"], start=1):
        earlier = {key: letter for key, letter in letters.items() if owners[key] == row["owner"]}
        new = _letter(row, number, [pair for letter in earlier.values() for pair in letter.numbers])
        if reply_to := row.get("reply_to"):
            decision = Decision("start", letters=(letters[reply_to].id,))
        else:
            decision = decide(new, list(earlier.values()), row["text"])
        expected = case["expected"][row["id"]]
        assert decision.do == expected["do"], row["id"]
        names = {letter.id: key for key, letter in letters.items()}
        if "with" in expected:
            inside = [n for n in names if letters[names[n]].matter_id in decision.matters]
            assert sorted({names[n] for n in (*decision.letters, *inside)}) == expected["with"], row["id"]
        if expected.get("hint"):
            last = max(letter.day for letter in letters.values() if letter.matter_id)
            assert may_hint(new, new.counterparty_key, last), row["id"]
        if decision.do == "copy":
            continue
        if decision.do in ("start", "join"):
            matters += decision.do == "start"
            new = Letter(**{**new.__dict__, "matter_id": matters})
            for n in decision.letters:
                letters[names[n]] = Letter(**{**letters[names[n]].__dict__, "matter_id": matters})
        letters[row["id"]], owners[row["id"]] = new, row["owner"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Rechnungsnummer: RE-2026-00471", [("invoice", "RE202600471")]),
        ("Rechnung Nr. RE 2026/00471 vom 02.03.2026", [("invoice", "RE202600471")]),
        ("Rechnungsnummer 4711234 01.02.2026 480,00 EUR", [("invoice", "4711234")]),
        ("Rechnungsnummer 4711234 1.480,00 EUR", [("invoice", "4711234")]),
        ("Rechnungsnummer: 01.02.2026", []),
        ("Rechnungsnummer Kundennummer Datum", []),
        ("Rechnungsnummer: 123", []),
        ("Aktenzeichen: 12 O 345/25", [("case", "12O34525")]),
        ("Az.: 63-1/2025-0042", [("case", "63120250042")]),
        ("Geschäftszeichen 4711-22/9", [("case", "4711229")]),
        ("Your claim number: AB-998877", [("claim", "AB998877")]),
        ("Kundennummer: 4455667788\nRechnungsnummer: 4455667788", []),
        ("Kassenzeichen: 5.0100.123456.7\nAktenzeichen: 5.0100.123456.7", []),
    ],
)
def test_labelled_numbers(text: str, expected: list[tuple[str, str]]) -> None:
    assert [(r.kind, r.key) for r in references(text)] == expected


@pytest.mark.unit
def test_known_numbers_are_found_in_any_spelling_but_not_inside_other_digits() -> None:
    known = [("RE202600471", "invoice")]
    assert known_references("wegen RE 2026 / 00471 offen", known)
    assert not known_references("wegen RE 2026 / 004715 offen", known)
    assert not known_references("Leistung vom 2026-01-01", [("20260101", "invoice")])
    assert not known_references("10115 Berlin", [("10115", "invoice")])
    assert not known_references("IBAN DE89 3704 0044 0532 0130 00", [("37040044", "invoice")])


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kind", "lists"),
    [
        ("Account Statement", True),
        ("Kontoauszug", True),
        ("Kontoauszüge", True),
        ("Kreditkartenabrechnung", True),
        ("Hausgeldabrechnung", True),
        ("Invoice", False),
        ("Rechnung", False),
        ("Nebenkostenabrechnung", False),
        ("Mahnung", False),
        ("", False),
        (None, False),
    ],
)
def test_statements_list_the_numbers_of_others(kind: str | None, lists: bool) -> None:
    assert lists_other_letters(kind) is lists


def test_a_statement_is_also_known_by_the_start_of_its_title() -> None:
    assert lists_other_letters("Information", "Kontoauszug für das Jahr 2025")
    assert not lists_other_letters("Information", "Bitte senden Sie uns Ihre Kontoauszüge")


def test_dates() -> None:
    assert looks_like_date("20260101") and looks_like_date("01022026") and looks_like_date("310126")
    assert not looks_like_date("90010011") and not looks_like_date("7710032") and not looks_like_date("999999")


def _one(number: int, **values: object) -> Letter:
    return Letter(
        **{
            "id": number,
            "counterparty": "Muster GmbH",
            "day": date(2026, 1, number),
            "numbers": (("AB12345", "invoice"),),
            **values,
        }
    )


@pytest.mark.unit
def test_two_matters_with_the_number_are_asked_about() -> None:
    decision = decide(_one(3), [_one(1, matter_id=7), _one(2, matter_id=9)])
    assert (decision.do, decision.rule, decision.matters) == ("ask", "several", (7, 9))


@pytest.mark.unit
def test_an_unknown_sender_joins_nothing() -> None:
    assert decide(_one(2, counterparty=""), [_one(1)]).do == "none"
    assert decide(_one(2, counterparty=""), [_one(1, counterparty="")]).do == "none"


@pytest.mark.unit
def test_two_letters_of_one_day_are_a_copy_only_when_they_look_the_same() -> None:
    first = _one(1, kind="Formular")
    assert decide(_one(2, day=first.day, kind="Formular"), [first]).do == "copy"
    assert decide(_one(2, day=first.day, kind="Anschreiben"), [first]).do == "start"


@pytest.mark.unit
def test_quiet_after_ninety_days() -> None:
    assert is_quiet(date(2026, 1, 1), date(2026, 4, 1))
    assert not is_quiet(date(2026, 1, 1), date(2026, 3, 31))
    assert not is_quiet(None, date(2026, 3, 31))
