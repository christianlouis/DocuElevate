"""Which letters belong to one matter (#1935, #1936): fixed rules, no AI, no database.

Letters of one matter share a number: an invoice, claim or case number.  :func:`references` reads the labelled numbers
of a letter, :func:`known_references` finds numbers of earlier letters again in any spelling, and :func:`decide` says
what a new letter does.  Numbers that a person keeps for years (customer, contract, insurance and tax numbers, IBANs)
link nothing, otherwise every bill of one provider would end in the same matter.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from app.utils.contracts import provider_key
from app.utils.learned_identifiers import extract
from app.utils.payment_rules import MIN_DIGITS, MIN_NUMBER, similar, words

INVOICE = "invoice"
CLAIM = "claim"
CASE = "case"
ORDER = "order"
#: An order number joins a matter that exists, but never starts one: confirmation and invoice alone are no matter.
WEAK_KINDS = frozenset({ORDER})

#: After this many days the same number is asked about: authorities use file numbers again.
MAX_GAP_DAYS = 270
#: A letter of the same sender without a shared number may belong to a matter this young. Only ever a hint.
HINT_DAYS = 90
#: An open matter without an open date is done after this many days without a letter.
QUIET_DAYS = 90

#: Documents that list what others have billed. The numbers in them belong to other letters, not to their sender.
_LISTS = re.compile(
    r"konto-?ausz(?:ug|üge|uege)|umsatz(?:übersicht|uebersicht|liste|anzeige)|kreditkarten-?abrechnung"
    r"|(?:account|bank|card) statement|transaction (?:list|history)|haus-?geld-?abrechnung|wohn-?geld-?abrechnung",
    re.IGNORECASE,
)

MAX_TEXT = 200_000
MAX_REFERENCES = 30
MAX_KEY = 40

NONE = "none"
COPY = "copy"
START = "start"
JOIN = "join"
ASK = "ask"

#: How many characters are shown on each side of the number that a letter shares with another one.
PASSAGE_SIDE = 110

_NUMBER = r"(?:nummern?|nrn?\.?|no\.?)"
_LABELS: dict[str, tuple[str, ...]] = {
    INVOICE: (rf"rechnungs?[- ]?{_NUMBER}", rf"re\.?[- ]?{_NUMBER}", r"invoice (?:number|no\.?|id|#)"),
    CLAIM: (
        rf"schaden(?:s|fall)?[- ]?{_NUMBER}",
        rf"leistungsfall[- ]?{_NUMBER}",
        r"claims? (?:number|no\.?|reference|ref\.?)",
    ),
    CASE: (
        r"akten[- ]?zeichen",
        r"gesch(?:ä|ae)fts[- ]?zeichen",
        r"az\.?",
        rf"vorgangs[- ]?{_NUMBER}",
        rf"akten[- ]?{_NUMBER}",
        r"(?:case|file) (?:number|no\.?|reference|ref\.?)",
    ),
    ORDER: (rf"bestell(?:ungs)?[- ]?{_NUMBER}", rf"auftrags[- ]?{_NUMBER}", r"order (?:number|no\.?|id)"),
}
# As in learned_identifiers, but a group after a space may hold separators ("RE 2026/00471", "12 O 345/25").
# A date or an amount behind the number is not part of it.
_DATE = r"\d{1,2}\.\d{1,2}\.(?:\d{4}|\d{2})\b"
_VALUE = (
    r"[ \t]*[:#.]?[ \t]*(?:lautet[ \t]*)?"
    rf"(?!{_DATE})([A-Z0-9][A-Z0-9./-]*(?<![./-])\b"
    rf"(?: (?!{_DATE})(?:\d[A-Z0-9./-]{{0,14}}(?<![./-])|[A-Z])\b(?![.,:/]\d)){{0,4}})"
)
#: A number behind its label, in group 1; for other modules that look for labelled numbers.
NUMBER_VALUE = _VALUE
_LABELLED = [
    (kind, re.compile(r"\b(?i:" + "|".join(labels) + r")(?![a-zäöüß])" + _VALUE)) for kind, labels in _LABELS.items()
]
#: The payment reference of a municipality stays the same every year.
_LASTING = re.compile(r"\b(?i:kassen[- ]?zeichen)" + _VALUE)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")


@dataclass(frozen=True)
class Reference:
    """One number on a letter: its kind and how it is printed."""

    kind: str
    value: str

    @property
    def key(self) -> str:
        """The number without spaces and separators, in upper case."""
        return number_key(self.value)


@dataclass(frozen=True)
class Letter:
    """What the rules need to know about one letter."""

    id: int
    counterparty: str = ""
    day: date | None = None
    kind: str = ""
    amounts: frozenset[tuple[str, int]] = frozenset()
    #: Numbers that may link, key to kind. Lasting and refused numbers are left out by the caller.
    numbers: tuple[tuple[str, str], ...] = ()
    #: The matter the letter is in, if any.
    matter_id: int | None = None

    @property
    def counterparty_key(self) -> str:
        """The other side in the spelling that contracts compare."""
        return provider_key(self.counterparty)

    @property
    def strong(self) -> frozenset[str]:
        """The numbers that may start a matter."""
        return frozenset(key for key, kind in self.numbers if kind not in WEAK_KINDS)

    @property
    def weak(self) -> frozenset[str]:
        """The numbers that only join a matter that exists."""
        return frozenset(key for key, kind in self.numbers if kind in WEAK_KINDS)


@dataclass(frozen=True)
class Decision:
    """What a new letter does.

    ``letters`` are the letters that carry the shared number.  ``matters`` holds the matter to join, or all that fit
    when the person has to choose.  ``rule`` is ``number``, ``order``, ``other_sender``, ``long_gap`` or ``several``.
    """

    do: str
    rule: str = ""
    keys: frozenset[str] = frozenset()
    letters: tuple[int, ...] = ()
    matters: tuple[int, ...] = ()


def number_key(value: str | None) -> str:
    """Normalise a number: letters and digits only, upper case."""
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def is_strong_number(key: str) -> bool:
    """Is the number long enough to prove something?"""
    return MIN_NUMBER <= len(key) <= MAX_KEY and sum(ch.isdigit() for ch in key) >= MIN_DIGITS


def looks_like_date(key: str) -> bool:
    """Can the digits be read as a date, such as ``20260101`` or ``010126``?"""
    if not key.isdigit() or len(key) not in (6, 8):
        return False
    if len(key) == 8:
        readings = [(key[:4], key[4:6], key[6:]), (key[4:], key[2:4], key[:2])]
    else:
        readings = [("20" + key[:2], key[2:4], key[4:]), ("20" + key[4:], key[2:4], key[:2])]
    for year, month, day in readings:
        try:
            if 1900 <= date(int(year), int(month), int(day)).year <= 2099:
                return True
        except ValueError:
            continue
    return False


def lists_other_letters(kind: str | None, title: str | None = None) -> bool:
    """Whether a document quotes the numbers of others, as an account statement does with every invoice.

    The type decides, or a title that starts with it. "Please send your account statements" is a letter of its own.
    """
    return bool(_LISTS.search(kind or "") or _LISTS.match((title or "").strip()))


def references(text: str | None) -> list[Reference]:
    """Return the labelled numbers in *text* that may link letters, at most 30, without the lasting ones."""
    text = (text or "")[:MAX_TEXT]
    lasting = lasting_keys(text)
    found: dict[str, Reference] = {}
    for kind, pattern in _LABELLED:
        for match in pattern.finditer(text):
            reference = Reference(kind, match.group(1)[:200])
            if is_strong_number(reference.key) and reference.key not in lasting:
                found.setdefault(reference.key, reference)
    return list(found.values())[:MAX_REFERENCES]


def lasting_keys(text: str | None) -> frozenset[str]:
    """Return the numbers that *text* names as customer, contract, insurance or tax number, IBAN or Kassenzeichen."""
    text = (text or "")[:MAX_TEXT]
    raw = [identifier.value for identifier in extract(text)] + [m.group(1) for m in _LASTING.finditer(text)]
    return frozenset(number_key(value) for value in raw)


def known_references(text: str | None, known: Iterable[tuple[str, str]]) -> list[Reference]:
    """Return the numbers of earlier letters, given as key and kind, that *text* shows in any spelling.

    There is no label to rely on, so digits that can be a date or a postcode do not count, and IBANs are taken out.
    """
    text = _IBAN.sub(" ", (text or "")[:MAX_TEXT].upper())
    compact = number_key(text)
    found: dict[str, Reference] = {}
    for key, kind in known:
        if key in found or key not in compact or not is_strong_number(key):
            continue
        if looks_like_date(key) or (key.isdigit() and len(key) == MIN_NUMBER):
            continue
        body = r"[ \t./_-]{0,3}".join(re.escape(ch) for ch in key)
        match = re.search(rf"(?<![A-Z0-9]){body}(?![A-Z0-9])", text)
        if match:
            found[key] = Reference(kind, match.group(0))
    return list(found.values())[:MAX_REFERENCES]


def is_copy(a: Letter, b: Letter) -> bool:
    """Are these two scans of one letter: same sender, number, date and amount?"""
    return (
        bool(a.counterparty_key)
        and a.counterparty_key == b.counterparty_key
        and bool({key for key, _ in a.numbers} & {key for key, _ in b.numbers})
        and a.day is not None
        and a.day == b.day
        and a.amounts == b.amounts
        # Without an amount a claim form and its cover letter would look the same.
        and (bool(a.amounts) or (bool(a.kind) and a.kind == b.kind))
    )


def _related(new: Letter, earlier: Letter, text_words: frozenset[str]) -> bool:
    """Does another sender write about the same thing: is the first one named, or are the names similar?"""
    theirs = words(earlier.counterparty)
    return bool(theirs) and (theirs <= text_words or similar(theirs, words(new.counterparty)))


def _far(new: Letter, others: Iterable[Letter]) -> bool:
    """Is the closest of *others* more than :data:`MAX_GAP_DAYS` away?"""
    if new.day is None:
        return False
    gaps = [abs((new.day - other.day).days) for other in others if other.day]
    return bool(gaps) and min(gaps) > MAX_GAP_DAYS


def _ids(letters: Iterable[Letter]) -> tuple[int, ...]:
    return tuple(sorted({letter.id for letter in letters}))


def _matters(letters: Iterable[Letter]) -> tuple[int, ...]:
    return tuple(sorted({letter.matter_id for letter in letters if letter.matter_id is not None}))


def decide(new: Letter, earlier: list[Letter], text: str | None = None) -> Decision:
    """Say what *new* does, given the *earlier* letters of the same owner that share a number with it.

    Args:
        new: The letter that arrived.
        earlier: Letters of the same owner; those without a shared number are ignored.
        text: The text of the new letter, to see whether it names the sender of an earlier one.

    Returns:
        What to do. ``ask`` means one question; nothing is linked before the answer.
    """
    if not new.counterparty_key:
        return Decision(NONE)
    sharing = [other for other in earlier if other.id != new.id and new.strong & other.strong]
    same = [other for other in sharing if other.counterparty_key == new.counterparty_key]
    if any(is_copy(new, other) for other in same):
        return Decision(COPY)
    if same:
        keys = frozenset(key for other in same for key in new.strong & other.strong)
        matters = _matters(same)
        if len(matters) > 1:
            return Decision(ASK, "several", keys, _ids(same), matters)
        if _far(new, same):
            return Decision(ASK, "long_gap", keys, _ids(same), matters)
        return Decision(JOIN if matters else START, "number", keys, _ids(same), matters)

    ordered = [
        other
        for other in earlier
        if other.matter_id is not None
        and other.counterparty_key == new.counterparty_key
        and new.weak & other.weak
        and not _far(new, [other])
    ]
    if ordered:
        keys = frozenset(key for other in ordered for key in new.weak & other.weak)
        matters = _matters(ordered)
        if len(matters) > 1:
            return Decision(ASK, "several", keys, _ids(ordered), matters)
        return Decision(JOIN, "order", keys, _ids(ordered), matters)

    text_words = words((text or "")[:MAX_TEXT]) if sharing else frozenset()
    related = [other for other in sharing if _related(new, other, text_words)]
    if related:
        keys = frozenset(key for other in related for key in new.strong & other.strong)
        matters = _matters(related)
        return Decision(ASK, "several" if len(matters) > 1 else "other_sender", keys, _ids(related), matters)
    return Decision(NONE)


def may_hint(new: Letter, counterparty_key: str, last_day: date | None) -> bool:
    """May the page of *new* point to a matter of this counterparty, whose last letter is from *last_day*?"""
    return (
        bool(counterparty_key)
        and new.counterparty_key == counterparty_key
        and new.day is not None
        and last_day is not None
        and abs((new.day - last_day).days) <= HINT_DAYS
    )


def is_quiet(last_day: date | None, today: date) -> bool:
    """Has nothing arrived for :data:`QUIET_DAYS`?"""
    return last_day is not None and (today - last_day).days >= QUIET_DAYS


def passage(content: str, keys: Iterable[str], side: int = PASSAGE_SIDE) -> dict[str, str] | None:
    """Return the words around the first of *keys* in a letter, so that they show why it names that number."""
    flat = " ".join(content.split())
    for key in keys:
        # Keys are stored without the spaces and signs that a letter may print inside a number.
        found = re.search(r"(?<!\w)" + r"[\W_]{0,3}".join(map(re.escape, key)) + r"(?!\w)", flat, re.IGNORECASE)
        if found is None:
            continue
        before = flat[max(0, found.start() - side) : found.start()]
        after = flat[found.end() : found.end() + side]
        if found.start() > side:
            before = "… " + before.partition(" ")[2]
        if found.end() + side < len(flat):
            after = after.rpartition(" ")[0] + " …"
        return {"before": before, "number": found.group(), "after": after}
    return None
