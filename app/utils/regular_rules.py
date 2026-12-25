"""Which mail comes regularly and which letter is missing (#1947): fixed rules on dates and senders, no AI, no database.

A series is the same kind of letter from the same sender at a regular interval. The date on the letter counts, never
the day of the upload. :func:`missing_letters` returns the series whose next letter should have been filed by now. It
stays silent whenever there is another likely reason: nothing newer was filed, the letter is there under another name,
or a termination was filed.
"""

from __future__ import annotations

import datetime as dt
import itertools
import re
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from app.utils.contracts import is_one_off, provider_key
from app.utils.financial_accounts import is_statement
from app.utils.metadata_prompt import filename_date
from app.utils.payment_rules import words


@dataclass(frozen=True)
class Rhythm:
    """How a regular interval looks, in days, and how patient the check is."""

    step: float
    tolerance: int
    letters: int
    wait: int
    #: A hint that is older than this is an old story, for example right after an update.
    fresh: int


RHYTHMS = {
    "monthly": Rhythm(step=30.44, tolerance=8, letters=4, wait=21, fresh=31),
    "quarterly": Rhythm(step=91.3, tolerance=21, letters=4, wait=30, fresh=60),
    "yearly": Rhythm(step=365.25, tolerance=75, letters=3, wait=60, fresh=120),
}
#: Letters of a known yearly kind are a series after two years.
KNOWN_YEARLY_LETTERS = 2
#: Letters this close together are one arrival: copies, corrections, several pages scanned one by one.
SAME_ARRIVAL_DAYS = 15
#: How many intervals at least have to fit, when there are that many.
CHECKED_GAPS = 5

#: Kinds that are named differently every year, and that people miss when they need them. The first match counts.
_KNOWN = tuple(
    (name, re.compile(pattern, re.IGNORECASE))
    for name, pattern in (
        ("wage_tax", r"lohnsteuer-?bescheinigung|wage tax (?:statement|certificate)"),
        ("bank_tax", r"(?<!lohn)steuer-?bescheinigung|ertr(?:ä|ae)gnisaufstellung|tax certificate"),
        (
            "insurance",
            r"beitrags(?:bescheinigung|rechnung|mitteilung)|bescheinigung.{0,40}(?:beitr(?:ä|ae)ge|versicherung)"
            r"|insurance premium",
        ),
        (
            "running_costs",
            r"(?:neben|betriebs|heiz)kosten-?abrechnung|abrechnung.{0,20}(?:neben|betriebs|heiz)kosten",
        ),
        ("service_charge", r"(?:haus|wohn)geld-?(?:einzel|jahres)?-?abrechnung|service charge statement"),
        ("property_tax", r"grundsteuer|grundbesitzabgaben|property tax"),
        ("pension", r"renteninformation|standmitteilung|wertmitteilung|jahresmitteilung|pension statement"),
        ("yearly_bill", r"jahres-?(?:ab)?rechnung|verbrauchsabrechnung|annual (?:bill|statement)"),
        ("donation", r"zuwendungsbest|spendenbescheinigung|geldzuwendung|donation receipt"),
        ("payslip", r"(?:gehalts|entgelt|lohn|verdienst)abrechnung|bez(?:ü|ue)gemitteilung|payslip|pay slip"),
        ("vehicle_tax", r"kraftfahrzeugsteuer|kfz-steuer|vehicle tax"),
    )
)
KNOWN_KINDS = frozenset(name for name, _ in _KNOWN)

#: Mail that nobody waits for, even when it comes at regular intervals.
_NOT_AWAITED = re.compile(
    r"nutzungsbeding|gesch(?:ä|ae)ftsbeding|\bterms\b|privacy policy|datenschutzerkl|angebot|\boffer\b|einladung"
    r"|invitation|protokoll|werbung|advert|newsletter",
    re.IGNORECASE,
)
_TERMINATION = re.compile(r"k(?:ü|ue)ndigung|\bterminat|cancell?ation", re.IGNORECASE)
_CALENDAR_WORDS = re.compile(
    r"\b(?:januar|februar|m(?:ä|ae)rz|april|juni|juli|august|september|oktober|november|dezember"
    r"|january|february|march|june|july|october|december|quartal|quarter)\b"
)
_NAMELESS = frozenset({"", "unknown", "unbekannt"})


@dataclass(frozen=True)
class Letter:
    """What the rules know about one filed letter."""

    file_id: int
    day: dt.date
    #: The normalised sender, empty when the letter names none.
    sender_key: str
    kind_key: str
    sender: str
    title: str
    #: Every normalised name of the sender: the extraction stores a short and a printed one.
    names: frozenset[str] = frozenset()
    name_words: frozenset[str] = field(default_factory=frozenset)
    termination: bool = False
    awaited: bool = True
    #: Without a date of its own a letter is in no series; its day is the one it was filed on.
    dated: bool = True


@dataclass(frozen=True)
class Missing:
    """A series whose next letter is not there."""

    last: Letter
    rhythm: str
    expected: dt.date

    @property
    def key(self) -> tuple[str, str]:
        """The series: sender and kind."""
        return self.last.sender_key, self.last.kind_key


def _name(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return "" if provider_key(text) in _NAMELESS else text


def kind_key(title: str, document_type: str) -> str:
    """Return the kind of a letter: a known one, else the first telling word of the title without months and numbers."""
    for name, pattern in _KNOWN:
        if pattern.search(f"{title} {document_type}"):
            return name
    text = re.sub(r"[^a-zäöüß ]+", " ", _CALENDAR_WORDS.sub(" ", title.lower()))
    return next((word for word in text.split() if len(word) > 3), "")[:40]


def read_letter(file_id: int, metadata: dict[str, Any], filed_on: dt.date) -> Letter:
    """Return what the rules need from the stored details of a document that was filed on *filed_on*."""
    day = filename_date(str(metadata.get("filename") or ""))
    title = " ".join(str(metadata.get("title") or "").split())
    document_type = str(metadata.get("document_type") or "")
    names = [name for name in (_name(metadata.get(key)) for key in ("correspondent", "absender")) if name]
    text = f"{title} {document_type}"
    return Letter(
        file_id=file_id,
        day=dt.date.fromisoformat(day) if day else filed_on,
        sender_key=provider_key(names[0])[:200] if names else "",
        kind_key=kind_key(title, document_type),
        sender=names[0][:200] if names else "",
        title=title[:300],
        names=frozenset(key for key in map(provider_key, names) if key),
        name_words=words(*names),
        termination=bool(_TERMINATION.search(text)),
        awaited=not (_NOT_AWAITED.search(text) or is_one_off(document_type) or is_statement(metadata)),
        dated=day is not None,
    )


def arrivals(letters: Iterable[Letter]) -> list[Letter]:
    """Return one letter per arrival, oldest first."""
    found: list[Letter] = []
    for letter in sorted(letters, key=lambda one: (one.day, one.file_id)):
        if not found or (letter.day - found[-1].day).days > SAME_ARRIVAL_DAYS:
            found.append(letter)
    return found


def rhythm_of(days: list[dt.date], kind: str) -> str | None:
    """Return the rhythm of the newest *days* (ascending), or None. One arrival that was skipped earlier is fine."""
    for name, rhythm in RHYTHMS.items():
        needed = KNOWN_YEARLY_LETTERS if name == "yearly" and kind in KNOWN_KINDS else rhythm.letters
        if len(days) < needed:
            continue
        gaps = [(b - a).days for a, b in itertools.pairwise(days)][-max(needed - 1, CHECKED_GAPS) :]
        regular = sum(abs(gap - rhythm.step) <= rhythm.tolerance for gap in gaps)
        skipped = sum(abs(gap - 2 * rhythm.step) <= rhythm.tolerance for gap in gaps)
        if regular >= needed - 1 and skipped <= 1 and regular + skipped == len(gaps):
            return name
    return None


def _window(last: Letter, expected: dt.date, rhythm: str) -> tuple[dt.date, dt.date]:
    """Return the first and the last day on which the next letter may be dated and still be on time."""
    tolerance = dt.timedelta(days=RHYTHMS[rhythm].tolerance)
    return max(expected - tolerance, last.day + dt.timedelta(days=SAME_ARRIVAL_DAYS + 1)), expected + tolerance


def _has_arrived(last: Letter, expected: dt.date, rhythm: str, letters: Iterable[Letter]) -> bool:
    """Was the letter that follows *last* filed, perhaps under another name of its sender or without one?"""
    first, on_time = _window(last, expected, rhythm)
    for other in letters:
        if other.kind_key != last.kind_key or other.day < first:
            continue
        if last.names & other.names or (not other.names and other.day <= on_time):
            return True
        # "Wentzel Dr." and "Wentzel Dr. Immobilienmanagement", but not "Stadt Köln" and "Stadt Bonn".
        small, large = sorted((last.name_words, other.name_words), key=len)
        if small and small <= large:
            return True
    return False


def is_explained(last: Letter, expected: dt.date, rhythm: str, letters: list[Letter]) -> bool:
    """Was the letter filed after all, or is there another likely reason why it is not there?"""
    due = expected + dt.timedelta(days=RHYTHMS[rhythm].wait)
    first, _ = _window(last, expected, rhythm)
    for other in letters:
        if other.termination and other.day >= last.day and last.names & other.names:
            return True
        # Anything of this sender around that day may be the letter under another title.
        if first <= other.day <= due and last.names & other.names:
            return True
    return _has_arrived(last, expected, rhythm, letters)


def missing_letters(letters: Iterable[Letter], today: dt.date, ended: Collection[str] = ()) -> list[Missing]:
    """Return the series of one person whose next letter should be there by *today*, the longest awaited first.

    Args:
        letters: All letters of this person.
        today: The current day.
        ended: Normalised senders whose contracts have all ended.
    """
    known = [letter for letter in letters if letter.day <= today]
    newest = max((letter.day for letter in known if letter.dated), default=None)
    if newest is None:
        return []
    series: dict[tuple[str, str], list[Letter]] = defaultdict(list)
    for letter in known:
        if letter.dated and letter.awaited and not letter.termination and letter.sender_key and letter.kind_key:
            series[letter.sender_key, letter.kind_key].append(letter)
    found: dict[tuple[str, dt.date], Missing] = {}
    for (sender, kind), group in sorted(series.items()):
        if sender in ended:
            continue
        came = arrivals(group)
        name = rhythm_of([letter.day for letter in came], kind)
        if name is None:
            continue
        rhythm, last = RHYTHMS[name], came[-1]
        expected = last.day + dt.timedelta(days=round(rhythm.step))
        due = expected + dt.timedelta(days=rhythm.wait)
        # Without newer mail the person has probably just not scanned yet.
        if not due <= today <= due + dt.timedelta(days=rhythm.fresh) or newest < due:
            continue
        if is_explained(last, expected, name, known):
            continue
        # A bill and its receipt are one hint.
        found.setdefault((sender, last.day), Missing(last, name, expected))
    return sorted(found.values(), key=lambda one: (one.expected, one.key))
