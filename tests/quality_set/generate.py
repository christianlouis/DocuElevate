#!/usr/bin/env python3
"""Write ``stacks.json``: 100 invented letters in 20 scanned stacks with their expected results (#1535).

Everything is made up: senders, people, addresses and numbers. IBANs come from the documented test range. The
output depends only on this file, so the committed ``stacks.json`` can be checked against a fresh run.
Run: ``python tests/quality_set/generate.py``.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, NamedTuple

OUT = Path(__file__).resolve().parent / "stacks.json"
TEST_IBAN = "DE89 3704 0044 0532 0130 00"
BUSINESS = "Gewerbliche_Korrespondenz"
OFFICIAL = "Behoerdlicher_Brief"

MONTHS_DE = "Januar Februar März April Mai Juni Juli August September Oktober November Dezember".split()
MONTHS_EN = "January February March April May June July August September October November December".split()


class Recipe(NamedTuple):
    """One kind of letter. ``{…}`` fields are filled per letter."""

    sender: str
    address: str
    kinds: list[str]  # every kind that is a reasonable answer, the best one first
    subject: str
    body: list[str]
    form: bool = False  # a form or slip: no salutation and no closing


DE: dict[str, Recipe] = {
    "strom": Recipe(
        "Stadtwerke Musterstadt GmbH",
        "Am Kraftwerk 3, 12345 Musterstadt",
        ["Rechnung"],
        "Ihre Stromrechnung Nr. {ref}",
        [
            "für die Lieferstelle Beispielweg 1 berechnen wir Ihnen den Verbrauch vom {earlier} bis {before}.",
            "Verbrauch: 412 kWh. Grundpreis: 11,90 EUR. Rechnungsbetrag: {amount} EUR.",
            "Bitte überweisen Sie den Betrag bis zum {due} auf das Konto {iban}.",
        ],
    ),
    "steuer": Recipe(
        "Finanzamt Beispielstadt",
        "Amtsplatz 1, 12346 Beispielstadt",
        [OFFICIAL],
        "Bescheid für 2025 über Einkommensteuer, Steuernummer 21/815/{short}",
        [
            "die Einkommensteuer für das Jahr 2025 wird auf {amount} EUR festgesetzt.",
            "Der Bescheid ergeht nach § 165 Abs. 1 AO teilweise vorläufig.",
            "Gegen diesen Bescheid können Sie innerhalb eines Monats nach Bekanntgabe Einspruch einlegen.",
        ],
    ),
    "zahnarzt": Recipe(
        "Zahnarztpraxis Dr. Muster",
        "Lindenallee 8, 12345 Musterstadt",
        ["Rechnung"],
        "Liquidation Nr. {ref}",
        [
            "für die Behandlung am {before} erlaube ich mir zu berechnen:",
            "GOZ 2210 Vollkrone, Zahn 36, Faktor 2,3. Material- und Laborkosten laut Beleg.",
            "Gesamtbetrag: {amount} EUR, zahlbar bis {due}.",
        ],
    ),
    "hausrat": Recipe(
        "Beispiel Versicherung AG",
        "Versicherungsring 20, 50000 Beispielhausen",
        ["Vertrag", BUSINESS],
        "Nachtrag zum Versicherungsschein {ref}, Hausratversicherung",
        [
            "wir haben Ihren Vertrag wie gewünscht geändert. Dieser Nachtrag ist Bestandteil des Versicherungsvertrags.",
            "Versicherungssumme: 65.000 EUR. Jahresbeitrag: {amount} EUR. Gültig ab dem {due}.",
            "Bitte bewahren Sie den Nachtrag bei Ihren Vertragsunterlagen auf.",
        ],
    ),
    "spende": Recipe(
        "Tierhilfe Musterstadt e. V.",
        "Hundeweg 5, 12345 Musterstadt",
        ["Quittung", "Sonstiges"],
        "Bestätigung über Geldzuwendungen, Nr. {ref}",
        [
            "Art der Zuwendung: Geldspende. Betrag der Zuwendung: {amount} EUR.",
            "Tag der Zuwendung: {before}.",
            "Es wird bestätigt, dass die Zuwendung nur zur Förderung des Tierschutzes verwendet wird.",
        ],
        True,
    ),
    "mobilfunk": Recipe(
        "Funkhaus Mobil GmbH",
        "Sendemast 1, 60000 Beispielfurt",
        ["Rechnung"],
        "Ihre Mobilfunkrechnung {ref}",
        [
            "heute erhalten Sie Ihre Rechnung für die Rufnummer 0170 0000{short}.",
            "Tarif Beispiel L, Zeitraum {earlier} bis {before}. Zu zahlender Betrag: {amount} EUR.",
            "Wir buchen den Betrag am {due} von Ihrem Konto ab.",
        ],
    ),
    "nebenkosten": Recipe(
        "Hausverwaltung Muster & Partner",
        "Kellergasse 12, 12345 Musterstadt",
        [BUSINESS, "Rechnung"],
        "Nebenkostenabrechnung 2025, Wohnung {short}",
        [
            "anbei erhalten Sie die Abrechnung der Betriebskosten für das Jahr 2025.",
            "Ihr Anteil übersteigt die Vorauszahlungen. Es ergibt sich eine Nachzahlung von {amount} EUR.",
            "Bitte überweisen Sie die Nachzahlung bis zum {due}. Die Belege können Sie bei uns einsehen.",
        ],
    ),
    "bibliothek": Recipe(
        "Stadtbibliothek Musterstadt",
        "Bücherplatz 2, 12345 Musterstadt",
        [OFFICIAL, BUSINESS],
        "Erinnerung an die Rückgabe, Ausweis {ref}",
        [
            "die Leihfrist für 2 Medien ist am {before} abgelaufen.",
            "Bitte geben Sie die Medien bis zum {due} zurück. Es ist eine Gebühr von 2,50 EUR angefallen.",
        ],
    ),
    "konto": Recipe(
        "Beispiel Bank AG",
        "Geldstraße 7, 60000 Beispielfurt",
        ["Kontoauszug"],
        "Kontoauszug Nr. {short}",
        [
            "Konto {iban}. Kontostand am {earlier}: 1.204,17 EUR.",
            "Lastschrift Stadtwerke 94,21 EUR. Gehalt Musterfirma 2.310,00 EUR. Kartenzahlung Markt {amount} EUR.",
            "Einwendungen gegen den Auszug erheben Sie bitte innerhalb von sechs Wochen.",
        ],
        True,
    ),
    "elektro": Recipe(
        "Elektro Beispiel e. K.",
        "Kabelweg 4, 12345 Musterstadt",
        ["Rechnung"],
        "Rechnung {ref}",
        [
            "für die Arbeiten vom {before} stellen wir in Rechnung:",
            "Verteilerkasten erneuert, 6 Arbeitsstunden zu 68,00 EUR, Material laut Aufstellung.",
            "Rechnungsbetrag inklusive 19 % MwSt.: {amount} EUR. Zahlbar ohne Abzug bis {due}.",
        ],
    ),
    "kita": Recipe(
        "Kita Sonnenschein gGmbH",
        "Spielwiese 9, 12345 Musterstadt",
        [BUSINESS, "Einladung"],
        "Einladung zum Elternabend",
        [
            "wir laden Sie herzlich zum Elternabend am {due} um 19:30 Uhr in den Gruppenraum ein.",
            "Wir sprechen über den Ausflug, die Schließtage und das Sommerfest.",
            "Bitte geben Sie uns kurz Bescheid, ob Sie kommen.",
        ],
    ),
    "apotheke": Recipe(
        "Apotheke am Markt",
        "Marktplatz 3, 12345 Musterstadt",
        ["Quittung"],
        "Quittung Nr. {ref}",
        [
            "1 x Ibuprofen 400 mg, 1 x Hustensaft, 2 x Pflaster.",
            "Summe: {amount} EUR. Bezahlt mit Karte. Vielen Dank für Ihren Einkauf.",
        ],
        True,
    ),
    "buergeramt": Recipe(
        "Stadt Musterstadt, Bürgeramt",
        "Rathausplatz 1, 12345 Musterstadt",
        [OFFICIAL],
        "Ihr Personalausweis läuft ab, Aktenzeichen BA-{ref}",
        [
            "Ihr Personalausweis verliert am {due} seine Gültigkeit.",
            "Bitte beantragen Sie rechtzeitig einen neuen Ausweis. Bringen Sie dazu ein biometrisches Foto mit.",
            "Die Gebühr beträgt 37,00 EUR.",
        ],
    ),
    "krankenkasse": Recipe(
        "Musterkasse Gesundheit",
        "Heilstraße 30, 10000 Beispielburg",
        [BUSINESS, OFFICIAL],
        "Ihr Antrag auf Kostenübernahme, Vorgang {ref}",
        [
            "wir haben Ihren Antrag vom {earlier} geprüft und übernehmen die Kosten für 6 Behandlungen.",
            "Die Zusage gilt bis zum {due}. Bitte legen Sie dieses Schreiben in der Praxis vor.",
        ],
    ),
    "miete": Recipe(
        "Wohnbau Musterstadt eG",
        "Genossenschaftsweg 11, 12345 Musterstadt",
        ["Vertrag"],
        "Mietvertrag über einen Stellplatz, Nr. {ref}",
        [
            "§ 1 Mietsache: Vermietet wird der Stellplatz {short} in der Tiefgarage Beispielweg 1.",
            "§ 2 Mietzeit: Das Mietverhältnis beginnt am {due} und läuft auf unbestimmte Zeit.",
            "§ 3 Miete: Die monatliche Miete beträgt {amount} EUR.",
        ],
        True,
    ),
    "moebel": Recipe(
        "Möbelhaus Beispiel",
        "Sofapark 1, 12347 Musterdorf",
        ["Werbung"],
        "Nur für kurze Zeit: 20 % auf alle Sofas",
        [
            "Feiern Sie mit uns Jubiläum! Bis zum {due} schenken wir Ihnen 20 % Rabatt auf alle Polstermöbel.",
            "Kommen Sie vorbei, der Kaffee geht auf uns. Angebot nicht mit anderen Aktionen kombinierbar.",
        ],
    ),
    "verein": Recipe(
        "Turnverein Musterstadt 1899 e. V.",
        "Sportplatz 1, 12345 Musterstadt",
        ["Einladung"],
        "Einladung zur Mitgliederversammlung",
        [
            "der Vorstand lädt alle Mitglieder zur ordentlichen Mitgliederversammlung am {due} um 19:00 Uhr ein.",
            "Tagesordnung: 1. Bericht des Vorstands, 2. Kassenbericht, 3. Wahlen, 4. Verschiedenes.",
        ],
    ),
    "oma": Recipe(
        "Hannelore Beispiel",
        "Rosenweg 14, 23456 Altmuster",
        ["Privater_Brief"],
        "Grüße aus Altmuster",
        [
            "wie schön, dass ihr am {before} hier wart. Der Garten ist seitdem noch bunter geworden.",
            "Das Rezept für den Pflaumenkuchen habe ich dir unten aufgeschrieben: 500 g Mehl, 200 g Butter, 1 kg Pflaumen.",
            "Kommt bald wieder, ich freue mich auf euch.",
        ],
    ),
}

EN: dict[str, Recipe] = {
    "water": Recipe(
        "Sampleton Water Ltd",
        "1 Reservoir Road, Sampleton SP1 1AA",
        ["Rechnung"],
        "Your water bill, account {ref}",
        [
            "This bill covers your water use from {earlier} to {before}.",
            "Amount due: GBP {amount}. Please pay by {due}.",
        ],
    ),
    "tax_en": Recipe(
        "Sampleton Revenue Office",
        "Civic Square, Sampleton SP1 2BB",
        [OFFICIAL],
        "Notice of assessment for 2025, reference {ref}",
        [
            "We have assessed your income tax for the year 2025 at GBP {amount}.",
            "If you disagree with this decision, you can appeal within 30 days of the date of this notice.",
        ],
    ),
    "bank_en": Recipe(
        "Example Bank plc",
        "20 Ledger Street, Exampleford EX2 3CC",
        ["Kontoauszug"],
        "Statement of account no. {short}",
        [
            "Opening balance on {earlier}: GBP 804.17.",
            "Card payment Corner Shop GBP {amount}. Salary Sample Works GBP 2,310.00.",
            "Please check this statement and tell us about errors within 60 days.",
        ],
        True,
    ),
    "insurance_en": Recipe(
        "Placeholder Insurance plc",
        "8 Cover Lane, Exampleford EX4 5DD",
        ["Vertrag", BUSINESS],
        "Home insurance policy schedule, policy {ref}",
        [
            "This schedule forms part of your insurance contract with us. Keep it with your policy documents.",
            "Sum insured: GBP 60,000. Annual premium: GBP {amount}. Cover starts on {due}.",
        ],
    ),
    "garage": Recipe(
        "Miller & Example Garage",
        "Workshop Yard 5, Sampleton SP3 6EE",
        ["Rechnung"],
        "Invoice {ref}",
        [
            "Annual service carried out on {before}: oil, filters, brake pads, 3 hours of labour.",
            "Total including VAT: GBP {amount}. Payment is due by {due}.",
        ],
    ),
    "clinic": Recipe(
        "Sampleton Eye Clinic",
        "Vision Park 2, Sampleton SP4 7FF",
        [BUSINESS],
        "Your appointment, patient number {ref}",
        [
            "We have booked your eye examination for {due} at 10:15.",
            "Please bring your glasses and a list of your medicines. Do not drive home afterwards.",
        ],
    ),
    "council": Recipe(
        "Sampleton Town Council",
        "Town Hall, Sampleton SP1 1ZZ",
        [OFFICIAL],
        "Resident parking permit, case {ref}",
        [
            "Your application of {earlier} has been approved. The permit is valid until {due}.",
            "Display the permit behind the windscreen at all times.",
        ],
    ),
    "charity": Recipe(
        "Sampleton Animal Rescue",
        "Kennel Lane 7, Sampleton SP5 8GG",
        ["Quittung", "Sonstiges"],
        "Donation receipt no. {ref}",
        ["Received with thanks: GBP {amount} on {before}.", "This receipt can be used for your tax return."],
        True,
    ),
    "gym": Recipe(
        "Example Fitness Club",
        "Muscle Mews 1, Exampleford EX6 9HH",
        ["Werbung"],
        "Join now and train two months for free",
        [
            "New year, new you! Sign up before {due} and your first two months are on us.",
            "Bring a friend and you both get a free towel. Terms and conditions apply.",
        ],
    ),
    "friend": Recipe(
        "Robin Example",
        "Seaview Cottage, Placeholder Bay PB1 1AB",
        ["Privater_Brief"],
        "News from the coast",
        [
            "It was lovely to see you all on {before}. The dog still looks for you every morning.",
            "We finally painted the kitchen, and it is very yellow. Come and see it soon.",
        ],
    ),
}

FILLER_DE = [
    "Hinweise zum Datenschutz: Wir verarbeiten Ihre Angaben nur, soweit es für die Bearbeitung erforderlich ist.",
    "Aufstellung der Positionen: Pos. 1 Grundleistung, Pos. 2 Zusatzleistung, Pos. 3 Fahrtkosten, Pos. 4 Material.",
    "Erläuterung der Berechnung: Die Werte wurden taggenau ermittelt und kaufmännisch gerundet.",
    "Allgemeine Bedingungen: Änderungen bedürfen der Textform. Sollte eine Regelung unwirksam sein, bleibt der Rest gültig.",
    "Rechtsbehelfsbelehrung und Fristen: Maßgeblich ist der Tag, an dem Ihnen dieses Schreiben zugegangen ist.",
    "Häufige Fragen: Unsere Antworten finden Sie auch an den Aushängen in unseren Räumen.",
]
FILLER_EN = [
    "Data protection: we use your details only as far as we need them to handle this matter.",
    "Breakdown: item 1 basic service, item 2 additional service, item 3 travel, item 4 materials.",
    "How we calculated this: all values were worked out per day and rounded to two decimals.",
    "General terms: changes must be made in writing. If one term is invalid, the others stay in force.",
    "Your rights and time limits: what counts is the day on which you received this letter.",
    "Frequently asked questions: you will also find our answers on the notice boards in our offices.",
]

# (key, language, difficulties, letters as "recipe:pages"). "~" before a recipe: later pages carry no page numbers.
STACKS: list[tuple[str, str, list[str], list[str]]] = [
    ("de-sheets-1", "de", ["sheets"], ["strom:2", "steuer:3", "zahnarzt:1", "hausrat:2", "spende:1"]),
    ("de-sheets-2", "de", ["sheets", "skewed"], ["mobilfunk:2", "nebenkosten:3", "bibliothek:1", "konto:2", "kita:1"]),
    ("de-sheets-3", "de", ["sheets", "duplex"], ["elektro:1", "apotheke:1", "buergeramt:3", "oma:1", "verein:1"]),
    ("de-plain-1", "de", ["plain"], ["krankenkasse:1", "strom:2", "kita:1", "steuer:2", "elektro:1"]),
    ("de-plain-2", "de", ["plain"], ["verein:1", "mobilfunk:2", "buergeramt:1", "zahnarzt:1", "hausrat:2"]),
    ("de-plain-3", "de", ["plain"], ["oma:2", "bibliothek:1", "nebenkosten:2", "krankenkasse:1", "strom:1"]),
    ("de-duplex-1", "de", ["duplex"], ["steuer:3", "elektro:1", "hausrat:3", "bibliothek:1", "strom:1"]),
    ("de-duplex-2", "de", ["duplex"], ["zahnarzt:1", "kita:1", "mobilfunk:3", "oma:1", "krankenkasse:2"]),
    ("de-skewed-1", "de", ["skewed"], ["buergeramt:1", "strom:2", "verein:1", "nebenkosten:2", "elektro:1"]),
    ("de-long-1", "de", ["long"], ["mobilfunk:2", "steuer:5", "kita:1", "~hausrat:5", "zahnarzt:1"]),
    ("de-long-2", "de", ["long", "duplex"], ["krankenkasse:2", "~nebenkosten:5", "elektro:1", "miete:5", "verein:1"]),
    ("de-same-1", "de", ["same_sender"], ["strom:1", "strom:1", "steuer:2", "steuer:2", "kita:1"]),
    ("de-same-2", "de", ["same_sender"], ["zahnarzt:1", "konto:2", "konto:2", "elektro:1", "elektro:1"]),
    ("de-forms-1", "de", ["forms"], ["apotheke:1", "spende:1", "moebel:1", "konto:1", "miete:2"]),
    ("en-sheets-1", "en", ["sheets", "duplex"], ["water:2", "tax_en:3", "garage:1", "clinic:1", "charity:1"]),
    ("en-plain-1", "en", ["plain"], ["insurance_en:2", "council:1", "water:1", "friend:1", "garage:2"]),
    ("en-skewed-1", "en", ["skewed"], ["clinic:1", "bank_en:2", "tax_en:2", "gym:1", "council:1"]),
    ("en-long-1", "en", ["long"], ["garage:2", "~insurance_en:5", "friend:1", "tax_en:5", "water:1"]),
    ("en-same-1", "en", ["same_sender", "duplex"], ["water:1", "water:1", "council:2", "council:1", "clinic:1"]),
    ("en-forms-1", "en", ["forms"], ["charity:1", "bank_en:1", "gym:1", "charity:1", "garage:1"]),
]


def _day(value: date, language: str, style: int) -> str:
    """Write a date the way letters do; *style* picks one of the usual forms."""
    if language == "de":
        return [f"{value:%d.%m.%Y}", f"{value.day}. {MONTHS_DE[value.month - 1]} {value.year}"][style % 2]
    month = MONTHS_EN[value.month - 1]
    return [f"{value.day} {month} {value.year}", f"{month} {value.day}, {value.year}"][style % 2]


def _letter(number: int, language: str, spec: str) -> dict[str, Any]:
    """Build one letter: the lines of every page and the expected result."""
    key, _, count = spec.partition(":")
    numbered = not key.startswith("~")
    recipe = (DE if language == "de" else EN)[key.lstrip("~")]
    pages = int(count)
    written = date(2026, 1, 12) + timedelta(days=(number * 37) % 330)
    cents = 1900 + (number * 7919) % 90000
    amount = f"{cents // 100},{cents % 100:02d}" if language == "de" else f"{cents // 100}.{cents % 100:02d}"
    values = {
        "ref": f"{2600000 + number * 4271}",
        "short": f"{100 + number * 7}",
        "amount": amount,
        "iban": TEST_IBAN,
        "earlier": _day(written - timedelta(days=41), language, number),
        "before": _day(written - timedelta(days=9), language, number),
        "due": _day(written + timedelta(days=21), language, number),
    }
    german = language == "de"
    recipient = ["Erika Musterfrau", "Beispielweg 1", "12345 Musterstadt"]
    if not german:
        recipient = ["Alex Sample", "14 Placeholder Street", "Sampleton SP9 9XX"]
    subject = recipe.subject.format(**values)
    day = _day(written, language, number)
    first = [
        recipe.sender,
        recipe.address,
        "",
        *recipient,
        "",
        ("Datum: " if german else "Date: ") + day,
        "",
        subject,
        "",
    ]
    if not recipe.form:
        private = recipe.kinds[0] == "Privater_Brief"
        if german:
            first += ["Liebe Erika," if private else "Sehr geehrte Frau Musterfrau,", ""]
        else:
            first += ["Dear Alex," if private else "Dear Alex Sample,", ""]
    for paragraph in recipe.body:
        first += [paragraph.format(**values), ""]
    closing = [("Mit freundlichen Grüßen" if german else "Yours sincerely"), recipe.sender]
    filler = FILLER_DE if german else FILLER_EN
    result = [first]
    for index in range(1, pages):
        body = [filler[(number + index + offset) % len(filler)] for offset in range(3)]
        head = [f"{recipe.sender}, {subject}", ""] if numbered else []
        result.append(head + [line for paragraph in body for line in (paragraph, "")])
    if not recipe.form:
        result[-1] += closing
    if numbered and pages > 1:
        for index, lines in enumerate(result, start=1):
            lines += ["", f"Seite {index} von {pages}" if german else f"Page {index} of {pages}"]
    return {
        "id": f"letter-{number:03d}",
        "expected": {"absender": recipe.sender, "date": written.isoformat(), "kommunikationsart": recipe.kinds},
        "pages": result,
    }


def build() -> dict[str, Any]:
    """Return all stacks."""
    stacks, number = [], 0
    for key, language, difficulties, specs in STACKS:
        letters = []
        for spec in specs:
            number += 1
            letters.append(_letter(number, language, spec))
        stacks.append({"key": key, "language": language, "difficulties": difficulties, "letters": letters})
    return {"version": 1, "stacks": stacks}


def main() -> None:
    """Write the file."""
    OUT.write_text(json.dumps(build(), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
