"""Possible dates of a document, each with its meaning. All documents are invented."""

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.utils.date_candidates import date_candidates, date_suggestions

pytestmark = pytest.mark.unit
TODAY = date(2026, 12, 28)


def _found(text):
    return [(one.day.isoformat(), one.kind) for one in date_candidates(text, today=TODAY)]


REPORT = """Labor Beispiel  Muster, Erika geb.: 02.03.1980 W 12345 B
Probenentnahme: 03.11.2026 08:15
Probeneingang: 04.11.2026 10:30
Muster, Erika
02.03.1980
Befunddruck: 05.11.2026 14:00"""


def test_a_report_offers_print_receipt_and_sample_but_never_the_birthday():
    assert _found(REPORT) == [("2026-11-05", "printed"), ("2026-11-04", "received"), ("2026-11-03", "sampled")]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Musterstadt, den 5. November 2026", [("2026-11-05", "issued")]),
        ("Eingangsdatum: 04.11.26", [("2026-11-04", "received")]),
        ("Druckdatum 2026-11-05", [("2026-11-05", "printed")]),
        ("Eingang: 04.11.2026 Druck: 05.11.2026", [("2026-11-05", "printed"), ("2026-11-04", "received")]),
        ("Rechnungsdatum:\n03.11.2026", [("2026-11-03", "issued")]),
        ("Date: November 3, 2026", [("2026-11-03", "issued")]),
        ("Shipped 11/25/2026", [("2026-11-25", "sent")]),
        ("Deutsche Post IM 15.12.25 3,45", [("2025-12-15", "postmark")]),
        ("Notiz 03.11.2026", [("2026-11-03", "other")]),
        ("zahlbar bis 17.11.2026", []),
        ("gültig ab 01.11.2026", []),
        ("Zeitraum 01.10.2026 - 31.10.2026", []),
        ("vom 01.10.2026 bis 31.10.2026", []),
        ("Datum: 01.01.2027", []),  # after today
        ("Datum: 31.02.2026", []),
        ("Version 1.2.3.4, Tel. 01.02.03.04.05", []),
        ("geboren am 02.03.1980, Datum: 02.03.1980", []),
        (None, []),
    ],
)
def test_candidates(text, expected):
    assert _found(text) == expected


def test_each_day_once_with_its_best_meaning_and_at_most_four():
    lines = ["03.11.2026", "Datum: 03.11.2026", *(f"{day:02d}.10.2026" for day in range(1, 9))]
    found = _found("\n".join(lines))
    assert found[0] == ("2026-11-03", "issued")
    assert len(found) == 4


def test_the_quote_is_short_and_holds_the_date():
    quote = date_candidates("x " * 100 + "Datum: 03.11.2026" + " y" * 100, today=TODAY)[0].quote
    assert "Datum: 03.11.2026" in quote and len(quote) <= 82


def test_suggestions_are_ready_to_show_and_stop_at_the_upload():
    record = SimpleNamespace(ocr_text=f"{REPORT}\nDatum: 01.12.2026", created_at=datetime(2026, 11, 20))
    first, *rest = date_suggestions(record, "de")
    assert first == {
        "value": "2026-11-05",
        "shown": "05. November 2026",
        "meaning": "Druck",
        "evidence": "Befunddruck: 05.11.2026 14:00",
    }
    assert [one["meaning"] for one in rest] == ["Eingang", "Entnahme"]
