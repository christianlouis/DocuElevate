"""The rules that tell a second scan of a letter from another letter of the same sender. All letters are invented."""

from datetime import date

import pytest

from app.utils.duplicate_rules import (
    DIFFERENT,
    KIND_INSIDE,
    KIND_MORE,
    SAME,
    SIMILAR,
    Content,
    amounts_in,
    compare,
    days_in,
    has_text,
    months_in,
    numbers_in,
    plain,
    search_keys,
)

LETTER = """Waldhaus Heizungsbau GmbH, Tannenweg 7, 12345 Musterstadt
Frau Erika Beispiel, Ahornallee 12, 54321 Beispielhausen
RECHNUNG Nr. {number} vom {day}
Kundennummer 4455667
Position Menge Bezeichnung Einzelpreis Gesamtpreis
1,00 Wartung und Reinigung des Heizkessels im Keller, Anlage A{plant}
Monteur Specht am {visit}: Filter gereinigt, Druck geprüft, Dichtung {part} ersetzt
Nettobetrag {net} EUR, Mehrwertsteuer 19 Prozent, Rechnungsbetrag {total} EUR
Zahlbar innerhalb von 14 Tagen ohne Abzug auf das Konto DE02 1203 0000 0000 2020 51
Bitte geben Sie bei der Überweisung die Rechnungsnummer an. Wir danken für Ihren Auftrag.
"""


def invoice(number="R3301", day="24.04.2025", total="455,77", **more) -> str:
    values = {"plant": "00490", "visit": "23.04.2025", "part": "778812", "net": "383,00", **more}
    return LETTER.format(number=number, day=day, total=total, **values)


def content(text: str, number="R3301", day=date(2025, 4, 24), cents=45577) -> Content:
    return Content(text, day, (number,) if number else (), (cents,) if cents else (), "Waldhaus Heizungsbau GmbH")


def test_same_letter_read_twice_with_reading_errors():
    misread = invoice().replace("Waldhaus", "Wa1dhaus").replace("Ahornallee", "Ahomallee").replace("Filter", "Fi1ter")
    found = compare(content(misread), content(invoice()))
    assert found.percent >= 95
    assert {fact.key: fact.verdict for fact in found.facts} == dict.fromkeys(
        ("reference", "date", "amount", "sender"), SAME
    )


def test_next_invoice_of_the_same_sender_is_another_letter():
    """Nearly every word is the same, even the day; the number, the plant and the amount are not."""
    other = invoice("R3302", total="99,37", plant="00512", part="100234", net="83,50")
    found = compare(content(other, "R3302", cents=9937), content(invoice()))
    assert found.words >= 75
    assert found.percent < 40


def test_statement_of_the_next_month_is_another_letter():
    july = "Your statement for July 2024. Balance and movements of your savings account at the Example Bank. " * 2
    august = july.replace("July", "August")
    assert compare(Content(august), Content(july)).percent < 80
    assert compare(Content(july), Content(july)).percent >= 90


def test_first_page_alone_is_a_part():
    appendix = " ".join(f"General terms, clause {n}: the customer checks item {n * 7919} carefully." for n in range(60))
    found = compare(content(invoice()), content(invoice() + appendix))
    assert (found.kind, found.percent >= 90) == (KIND_INSIDE, True)
    back = compare(content(invoice() + appendix[:1400]), content(invoice()))
    assert back.kind == KIND_MORE
    assert back.words_back >= 99


def test_look_only_speaks_for_a_duplicate():
    blurred = Content(" ".join(invoice().split()[::2]))
    plain_result = compare(blurred, content(invoice())).percent
    assert compare(blurred, content(invoice()), look=0.4).percent == plain_result
    assert compare(blurred, content(invoice()), look=1.0).percent >= plain_result


@pytest.mark.parametrize(
    ("ours", "theirs", "verdict"),
    [
        ("1 332 314 2", "1332314 2; 13", SAME),  # the AI puts several numbers into one field
        ("R-3301", "R3301", SAME),
        ("R3301", "R3302", SIMILAR),
        ("R3301", "K998877", DIFFERENT),
    ],
)
def test_numbers_of_letters(ours, theirs, verdict):
    text = "A letter without any number of its own in the text that was read, only words and words and words."
    found = compare(Content(text, references=(ours,)), Content(text, references=(theirs,)))
    assert found.facts[0].verdict == verdict


def test_unknown_sender_says_nothing():
    found = compare(Content(invoice(), sender="Unknown"), Content(invoice(), sender="Waldhaus"))
    assert found.facts[3].verdict == "unknown"


def test_what_is_read_from_a_text():
    text = plain("Am 3. März 2025 und 04.05.25, 2025-06-07; Juli 2024; 1.234,56 EUR, 31.02.2025, Nr. 12-3456")
    assert days_in(text) == {date(2025, 3, 3), date(2025, 5, 4), date(2025, 6, 7)}
    assert {"2025/3", "2024/7"} <= months_in(text)
    assert 123456 in amounts_in(text)
    assert "123456" in numbers_in(text)


def test_keys_find_the_same_letter_again():
    misread = invoice().replace("Heizkessels", "Heizkesse1s").replace("Dichtung", "Dicht ung")
    one, two = search_keys(invoice()), search_keys(misread)
    assert len(one & two) >= len(one) * 0.6
    assert all(0 < key < 2**63 for key in one)
    assert not has_text("12 ab")
    assert not has_text(None)


def test_empty_texts_are_not_the_same():
    assert compare(Content(""), Content("")).percent < 50
