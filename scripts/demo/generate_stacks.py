#!/usr/bin/env python3
"""Write ``app/demo/stacks.json``: the three sample mail stacks of the public demo (#1534).

Everything is invented: senders, people, addresses and numbers.  IBANs come from the documented test range
(DE89 3704 0044 0532 0130 00).  The output is deterministic, so the committed file can be checked against a fresh run.
Run: ``python scripts/demo/generate_stacks.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / "app" / "demo" / "stacks.json"
TEST_IBAN = "DE89 3704 0044 0532 0130 00"
PERSON = "Erika Musterfrau"
ADDRESS = "Beispielweg 1, 12345 Musterstadt"

# key -> (title key, steps shown while the stack is "scanned", letters)
LETTERS = {
    "mixed": [
        ("Stadtwerke Musterstadt", "Rechnung", "2026-11-03", "Stromrechnung November", 2, 94.21, "2026-11-17"),
        (
            "Finanzamt Beispielstadt",
            "Behoerdlicher_Brief",
            "2026-11-05",
            "Bescheid Einkommensteuer 2025",
            3,
            None,
            None,
        ),
        ("Dr. Muster, Zahnarztpraxis", "Rechnung", "2026-11-07", "Zahnarztrechnung Brücke", 1, 842.5, "2026-11-30"),
        ("Beispiel Versicherung AG", "Vertrag", "2026-11-09", "Beitragsanpassung Hausrat", 2, None, None),
        ("Tierhilfe Musterstadt e.V.", "Quittung", "2026-11-11", "Spendenbescheinigung 2026", 1, 120.0, None),
    ],
    "no_sheets": [
        ("Telekom Beispiel GmbH", "Rechnung", "2026-10-28", "Mobilfunkrechnung Oktober", 2, 39.99, "2026-11-12"),
        (
            "Hausverwaltung Muster",
            "Gewerbliche_Korrespondenz",
            "2026-10-30",
            "Nebenkostenabrechnung 2025",
            3,
            214.3,
            "2026-12-01",
        ),
        (
            "Stadtbibliothek Musterstadt",
            "Behoerdlicher_Brief",
            "2026-11-02",
            "Erinnerung Medienrückgabe",
            1,
            None,
            "2026-11-20",
        ),
        ("Beispiel Bank AG", "Kontoauszug", "2026-11-03", "Kontoauszug Oktober", 2, None, None),
    ],
    "skewed": [
        (
            "Elektro Beispiel e.K.",
            "Rechnung",
            "2026-09-14",
            "Rechnung Austausch Verteilerkasten",
            2,
            1011.5,
            "2026-09-28",
        ),
        ("Kita Sonnenschein gGmbH", "Gewerbliche_Korrespondenz", "2026-09-20", "Beitragsbescheinigung", 1, None, None),
        ("Apotheke am Markt", "Quittung", "2026-09-22", "Beleg Privatrezept", 1, 64.9, None),
    ],
}
STACKS = {
    "mixed": ("Gemischter Stapel mit Trennblättern", True, False),
    "no_sheets": ("Stapel ohne Trennblätter", False, False),
    "skewed": ("Stapel mit gedrehter und schiefer Seite", True, True),
}


def _slug(text: str) -> str:
    table = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"})
    cleaned = "".join(c if c.isalnum() else "_" for c in text.translate(table))
    return "_".join(part for part in cleaned.split("_") if part)


def build() -> dict:
    """Return the data of all sample stacks."""
    stacks = []
    for key, (title, sheets, rotated) in STACKS.items():
        letters = []
        page = 1
        for sender, kind, date, subject, pages, amount, due in LETTERS[key]:
            lines = [sender, "", f"An: {PERSON}", ADDRESS, "", f"Datum: {date}", f"Betreff: {subject}"]
            if amount is not None:
                lines += [f"Betrag: {amount:.2f} EUR".replace(".", ",", 1)]
                lines += [f"IBAN: {TEST_IBAN}"]
            if due:
                lines += [f"Zahlbar bis: {due}"]
            letters.append(
                {
                    "sender": sender,
                    "empfaenger": PERSON,
                    "kommunikationsart": kind,
                    "date": date,
                    "title": subject,
                    "filename": f"{date}_{_slug(sender)}_{_slug(subject)}",
                    "pages": [page, page + pages - 1],
                    "amount_cents": round(amount * 100) if amount is not None else None,
                    "due_date": due,
                    "text": lines,
                }
            )
            page += pages + (1 if sheets else 0)
        steps = ["Upload", "Seiten erkennen", "Stapel trennen", "Texterkennung", "Metadaten", "Ablegen"]
        if rotated:
            steps.insert(2, "Seite drehen und geraderichten")
        stacks.append(
            {
                "key": key,
                "title": title,
                "separator_sheets": sheets,
                "rotated": rotated,
                "total_pages": page - 1,
                "steps": steps,
                "letters": letters,
            }
        )
    return {"version": 1, "stacks": stacks}


def main() -> None:
    """Write the file."""
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(build(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
