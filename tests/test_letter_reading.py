"""What an answer needs from a letter is read by fixed rules, and a doubt is a gap (#1943). All letters are invented."""

import datetime as dt

import pytest

from app.services.letter_pdf import Address
from app.utils import letter_reading as reading

pytestmark = pytest.mark.unit

OWN = Address(name="Karla Beispiel", street="Lindenweg 4", zip="50667", city="Köln")
GYM = "FitWerk Studio GmbH"


@pytest.mark.parametrize(
    ("text", "street", "town"),
    [
        (
            "FitWerk Studio GmbH · Ringstraße 12a · 50672 Köln\nKarla Beispiel\nLindenweg 4\n50667 Köln",
            "Ringstraße 12a",
            "50672 Köln",
        ),
        ("Fitwerk Studio, Postfach 10 20 30, 60001 Frankfurt am Main", "Postfach 10 20 30", "60001 Frankfurt am Main"),
        (
            "Ihre\nFitWerk Studio GmbH\nAm Alten Markt 5-7\nD-06108 Halle (Saale)\nTel. 0345 1",
            "Am Alten Markt 5-7",
            "06108 Halle (Saale)",
        ),
        ("FitWerk Studio GmbH\nKundenservice\nRingstr. 12\n50672 Köln Telefon 0221 123", "Ringstr. 12", "50672 Köln"),
        ("FitWerk Studio GmbH | Ringstr. 12 50672 Köln | HRB 12345", "Ringstr. 12", "50672 Köln"),
    ],
)
def test_the_address_next_to_the_name_is_found(text: str, street: str, town: str) -> None:
    found = reading.find_address(text, GYM, [OWN])
    assert found is not None
    assert (found.name, found.street, f"{found.zip} {found.city}") == (GYM, street, town)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "FitWerk Studio GmbH\nIhre Mitgliedschaft",
        # Only the person's own address, with the logo of the gym above it.
        "FitWerk Studio GmbH\nKarla Beispiel\nHauptstr. 1\n50667 Köln",
        "FitWerk Studio GmbH\nLindenweg 4\n50667 Köln",
        # Somebody else's address.
        "Andere Firma AG, Ringstr. 12, 50672 Köln",
        # Two branches, and nothing says which one.
        "FitWerk Studio GmbH, Ringstr. 12, 50672 Köln\nFitWerk Studio GmbH, Marktplatz 1, 53111 Bonn",
    ],
)
def test_a_doubtful_address_is_a_gap(text: str) -> None:
    assert reading.find_address(text, GYM, [OWN]) is None


def test_numbers_have_the_name_they_have_on_the_letter() -> None:
    text = "Kundennummer: 99887\nMitgliedsnummer 40-118233\nAktenzeichen: 12-345/26\nSteuernummer 214/5021/1234"
    assert reading.find_number(text, objection=False) == reading.Number("Mitgliedsnummer", "40-118233")
    assert reading.find_number(text, objection=True) == reading.Number("Aktenzeichen", "12-345/26")
    assert reading.label_of(text, "40 118233") == "Mitgliedsnummer"
    assert reading.label_of(text, "77") == "" and reading.find_number("Kundennummer: folgt", objection=False) is None


NOTE = """Rechtsbehelfsbelehrung
Gegen diesen Bescheid können Sie innerhalb eines Monats nach Bekanntgabe Widerspruch erheben.
Der Widerspruch ist bei der Stadt Musterstadt, Rathausplatz 1, einzulegen."""


def test_the_passage_about_objecting_is_quoted_as_printed() -> None:
    note = reading.find_objection_note("Bescheid über Abfallgebühren\nBetrag 120,00 EUR\n\n" + NOTE)
    assert note == NOTE
    without_heading = (
        "Sie zahlen 12 Euro. Einen Einspruch können Sie binnen zwei Wochen einlegen. Mit freundlichen Grüßen"
    )
    assert "Einspruch können Sie binnen zwei Wochen" in reading.find_objection_note(without_heading)
    assert reading.find_objection_note("Vielen Dank für Ihre Bestellung.") == ""


def test_the_notice_decides_the_word_before_its_sender_does() -> None:
    assert reading.objection_word("Finanzamt Köln-Mitte", "Einkommensteuerbescheid", "") == "Einspruch"
    assert reading.objection_word("Stadt Musterstadt", "Grundsteuerbescheid", NOTE) == "Widerspruch"
    assert reading.objection_word("Stadt Musterstadt", "Grundsteuerbescheid", "") == "Widerspruch"
    court = "Gegen diesen Bescheid kann innerhalb eines Monats Klage erhoben werden."
    assert reading.only_court(court) and not reading.only_court(NOTE)


def test_way_to_send() -> None:
    way = reading.way_to_send
    assert way(contract="Stromliefervertrag") == reading.BY_TEXT
    assert way(contract="Stromliefervertrag", since=dt.date(2014, 1, 1)) == reading.UNSURE
    assert way(contract="Mietvertrag Wohnung") == reading.BY_HAND == way(contract="Arbeitsvertrag")
    assert way(contract="Sportverein Mitgliedschaft") == reading.UNSURE == way(contract="")
    assert way(objection="Einspruch", tax_office=True) == reading.BY_TAX
    assert way(objection="Widerspruch") == reading.BY_HAND == way(objection="Einspruch")
