"""Read from a letter what an answer to it needs, by fixed rules and without AI (#1943).

The rules prefer a gap to a guess: an address only counts when the name of the sender stands with it, so that the
person's own address in the window of the envelope is never taken for the sender's.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from app.services.letter_pdf import Address
from app.utils.contracts import provider_key, reference_key
from app.utils.matter_rules import NUMBER_VALUE

MAX_TEXT = 200_000

# ---------------------------------------------------------------------------
# Address of the sender
# ---------------------------------------------------------------------------

_SPLIT = re.compile(r"[·•|;,]|\s[–—-]\s|\s{3,}")
_WORD = r"[A-ZÄÖÜ][A-Za-zÄÖÜäöüß.\-]*"
_TOWN = re.compile(
    r"(?<!\d)(?:D[- ]?)?(\d{5})[ \t]+"
    rf"((?:(?:Bad|Sankt|St\.|Markt|Hann\.)[ \t]+)?{_WORD}"
    rf"(?:[ \t]+(?:am|an|im|in|bei|ob|vor|a\.|b\.|i\.)(?:[ \t]+(?:der|dem|d\.))?[ \t]+{_WORD}|[ \t]*\([^)\d]{{2,20}}\))?)"
)
_STREET = re.compile(
    rf"({_WORD}(?:[ \t]+[A-Za-zÄÖÜäöüß.\-]+){{0,4}}[ \t]+\d{{1,4}}[ \t]?[a-zA-Z]?(?:[ \t]?[-/+][ \t]?\d{{1,4}}[a-z]?)?"
    r"|Postfach(?:[ \t]+\d[\d \t]{0,12}\d)?)$"
)
#: A line between name and street that belongs to an office. Any other line there may be a person.
_OFFICE = re.compile(r"service|abteilung|verwaltung|zentrale|stelle|team\b|referat|bereich|center|niederlassung", re.I)


def _street_key(value: str) -> str:
    text = re.sub(r"str(?:aße|asse|\.)?(?=[ \d]|$)", "str", value.lower())
    return re.sub(r"[^a-z0-9äöüß]", "", text)


def _street_at_end(value: str) -> str:
    found = _STREET.search(value.strip())
    return " ".join(found.group(1).split()) if found else ""


def _names(line: str, party: str) -> bool:
    return bool(party) and party in provider_key(line)


def _above(lines: list[str], index: int, party: str) -> bool:
    """Whether the block above line *index* starts with the name of the party."""
    before = lines[max(index - 2, 0) : index]
    if not before:
        return False
    if _names(before[-1], party):
        return not _TOWN.search(before[-1])
    return len(before) == 2 and bool(_OFFICE.search(before[-1])) and _names(before[0], party)


def find_address(text: str | None, name: str, own: Iterable[Address] = ()) -> Address | None:
    """Return the postal address that stands in *text* together with *name*, or ``None`` when there is none for sure.

    Args:
        text: The text of a letter.
        name: The sender of the letter.
        own: Addresses of the person, which are never the sender's.
    """
    party = provider_key(name)
    if len(party) < 3:
        return None
    mine = {(_street_key(one.street), one.zip) for one in own if one.street}
    lines = [line.strip() for line in (text or "")[:MAX_TEXT].splitlines() if line.strip()]
    found: Counter[tuple[str, str]] = Counter()
    shown: dict[tuple[str, str], Address] = {}
    in_line: set[tuple[str, str]] = set()
    for index, line in enumerate(lines):
        for town in _TOWN.finditer(line):
            before = _SPLIT.sub("\n", line[: town.start()]).strip().splitlines()
            street, single = "", False
            if before:
                street = _street_at_end(before[-1])
                head = line[: line.find(before[-1])] + before[-1][: before[-1].find(street)] if street else ""
                single = bool(street) and _names(head, party)
                if street and not single and not (not head.strip() and _above(lines, index, party)):
                    continue
            elif index:
                previous = lines[index - 1]
                street = _street_at_end(previous)
                if street and not (_above(lines, index - 1, party) or _names(previous[: -len(street)], party)):
                    continue
            if not street or len(street) > 80:
                continue
            key = (_street_key(street), town.group(1))
            if key in mine:
                continue
            found[key] += 1
            shown.setdefault(
                key, Address(name=name[:80], street=street, zip=town.group(1), city=town.group(2)[:80].rstrip("- "))
            )
            if single:
                in_line.add(key)
    if not found:
        return None
    ranked = found.most_common(2)
    if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
        return shown[ranked[0][0]]
    return shown[next(iter(in_line))] if len(in_line) == 1 else None


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Number:
    """A number with the name it has on the letter."""

    label: str
    value: str


_NR = r"(?:nummern?|nrn?\.?|no\.?)"
_LABELS: tuple[tuple[str, str], ...] = (
    ("Aktenzeichen", r"akten[- ]?zeichen|az\.?"),
    ("Geschäftszeichen", r"gesch(?:ä|ae)fts[- ]?zeichen|gz\.?"),
    ("Steuernummer", rf"steuer[- ]?{_NR}|st\.?-?nr\.?"),
    ("Bescheidnummer", rf"bescheid[- ]?{_NR}"),
    ("Kassenzeichen", r"kassen[- ]?zeichen"),
    ("Vertragsnummer", rf"vertrags[- ]?{_NR}"),
    ("Mitgliedsnummer", rf"mitglieds?[- ]?{_NR}"),
    ("Versicherungsnummer", rf"(?:versicherungs(?:schein)?|policen?)[- ]?{_NR}"),
    ("Vertragskonto", rf"vertragskonto(?:[- ]?{_NR})?"),
    ("Kundennummer", rf"kunden[- ]?{_NR}"),
)
_NUMBERS = {label: re.compile(rf"\b(?i:{words})(?![a-zäöüß])" + NUMBER_VALUE) for label, words in _LABELS}
OBJECTION_LABELS = (
    "Aktenzeichen",
    "Geschäftszeichen",
    "Bescheidnummer",
    "Steuernummer",
    "Kassenzeichen",
    "Kundennummer",
)
CANCELLATION_LABELS = ("Vertragsnummer", "Mitgliedsnummer", "Versicherungsnummer", "Vertragskonto", "Kundennummer")


def find_number(text: str | None, *, objection: bool) -> Number | None:
    """Return the first labelled number that the other side needs to find the case or the contract."""
    text = (text or "")[:MAX_TEXT]
    for label in OBJECTION_LABELS if objection else CANCELLATION_LABELS:
        for match in _NUMBERS[label].finditer(text):
            if sum(ch.isdigit() for ch in match.group(1)) >= 3:
                return Number(label, match.group(1)[:80])
    return None


def label_of(text: str | None, number: str) -> str:
    """Return what the letter calls *number*, or an empty string."""
    key = reference_key(number)
    text = (text or "")[:MAX_TEXT]
    for label, pattern in _NUMBERS.items():
        if key and any(reference_key(match.group(1)) == key for match in pattern.finditer(text)):
            return label
    return ""


# ---------------------------------------------------------------------------
# Objections
# ---------------------------------------------------------------------------

OBJECTION = "Widerspruch"
TAX_OBJECTION = "Einspruch"
WORDS = (OBJECTION, TAX_OBJECTION)
MAX_EXCERPT = 900

_HEADING = re.compile(
    r"rechts(?:behelfs|mittel)?-?\s?belehrung|belehrung über (?:den|ihre) rechtsbehelfe?|ihre rechte\b", re.I
)
_REMEDY = re.compile(r"\b(?:widerspr(?:uch|echen)|einspr(?:uch|echen)|klage)\b", re.I)
_TERM = re.compile(r"\b(?:monate?s?|wochen?|tagen?|frist|bekanntgabe|zustellung)\b", re.I)


def find_objection_note(text: str | None) -> str:
    """Return the passage that says whether, where and until when one can object, as it is printed; else empty."""
    text = re.sub(r"[ \t]+", " ", (text or "")[:MAX_TEXT])
    for heading in _HEADING.finditer(text):
        passage = text[heading.start() : heading.start() + MAX_EXCERPT]
        if _REMEDY.search(passage):
            return _whole(passage)
    for remedy in _REMEDY.finditer(text):
        near = text[max(remedy.start() - 200, 0) : remedy.end() + 200]
        if _TERM.search(near):
            start = max(text.rfind("\n\n", 0, remedy.start()), text.rfind(". ", 0, remedy.start()) + 1, 0)
            start = max(start, remedy.start() - 300)
            return _whole(text[start : start + MAX_EXCERPT // 2])
    return ""


def _whole(passage: str) -> str:
    """Cut a passage that is too long behind its last whole sentence."""
    if len(passage) >= MAX_EXCERPT // 2:
        end = passage.rfind(". ")
        end = max(end, passage.rfind(".\n"))
        if end > 100:
            passage = passage[: end + 1]
    return re.sub(r"\s*\n\s*", "\n", passage).strip()


def objection_word(sender: str, title: str, note: str) -> str:
    """Return ``Einspruch`` or ``Widerspruch``: what the notice itself says, else by its sender."""
    said = {word for word in WORDS if re.search(rf"\b{word}", note, re.I)}
    if len(said) == 1:
        return said.pop()
    tax = re.search(
        r"finanzamt|einkommen-?steuer|umsatz-?steuer|bußgeld|bussgeld|strafbefehl", f"{sender} {title}", re.I
    )
    return TAX_OBJECTION if tax else OBJECTION


def only_court(note: str) -> bool:
    """Whether the notice names a lawsuit and neither of the two objections."""
    return bool(re.search(r"\bklage\b", note, re.I)) and not any(re.search(word, note, re.I) for word in WORDS)


def is_notice(title: str, text: str | None) -> bool:
    """Whether a letter looks like one that people object to."""
    return "bescheid" in title.lower() or bool(find_objection_note(text))


# ---------------------------------------------------------------------------
# How the letter has to arrive
# ---------------------------------------------------------------------------

BY_TEXT = "text"
BY_TAX = "tax"
BY_HAND = "signature"
UNSURE = "unsure"

_HAND = re.compile(
    r"miet|pacht|wohnung|arbeits|anstellung|ausbildung|dienstvertrag|tenancy|rental|lease|employment", re.I
)
_CLUB = re.compile(r"verein|gewerkschaft|partei|genossenschaft", re.I)
_CONSUMER = re.compile(
    r"strom|gas\b|gasliefer|energie|mobilfunk|handy|telefon|internet|dsl|glasfaser|kabel|fitness|studio|abo\b|abonnement"
    r"|zeitung|zeitschrift|streaming|versicherung|police|policy|insurance|electricity|broadband|subscription|gym",
    re.I,
)
#: Terms agreed from here on may not ask for more than text form (§ 309 no. 13 BGB).
_TEXT_FORM_SINCE = dt.date(2016, 10, 1)


def way_to_send(
    *, objection: str = "", contract: str = "", since: dt.date | None = None, tax_office: bool = False
) -> str:
    """Return how a letter has to arrive: as text, by the tax rules, signed by hand, or ``unsure``.

    Args:
        objection: ``Widerspruch`` or ``Einspruch``; empty for a cancellation.
        contract: Words that say what kind of contract is cancelled.
        since: When the contract began.
        tax_office: Whether the objection goes to a tax office.
    """
    if objection:
        return BY_TAX if objection == TAX_OBJECTION and tax_office else BY_HAND
    if _HAND.search(contract):
        return BY_HAND
    if _CLUB.search(contract) or not _CONSUMER.search(contract):
        return UNSURE
    return UNSURE if since and since < _TEXT_FORM_SINCE else BY_TEXT
