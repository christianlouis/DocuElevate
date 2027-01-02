"""Whether two documents have the same content although their files differ: fixed rules, no AI, no database.

A letter that is scanned twice gives two different files, and the text recognition makes other mistakes each time. What
both have in common is their content: nearly all words, and above all the numbers. Two bills of one company also share
most words, but not their date, their number and their amount, so these three decide.

:func:`search_keys` gives a document a few dozen keys for finding candidates among thousands, :func:`compare` says how
sure it is that two documents are the same, and why.
"""

from __future__ import annotations

import math
import re
import unicodedata
import zlib
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date

#: So much of a text is read; the rest of a book changes nothing.
MAX_TEXT = 200_000
#: With less text than this a document can only be recognised by its look.
MIN_TEXT = 60
#: Measured on 450 real pictures: different ones reached 0.91 (a nearly empty frame 0.94), the same one photographed or
#: scanned again, turned by up to 2 degrees, mostly 0.93 and more.
_SAME_LOOK = 0.93
#: From this percentage on a person is asked.
ASK_FROM = 80

WORD_KEYS = 24
NUMBER_KEYS = 40
_NUMBER_KEY_BASE = 1 << 32
#: Shorter numbers, such as a year or a postcode's start, are in too many documents to find one by.
_KEY_DIGITS = 5
_SHINGLE = 7

SAME = "same"
SIMILAR = "similar"
DIFFERENT = "different"
UNKNOWN = "unknown"

KIND_SAME = "same"
"""Both hold the same content."""
KIND_INSIDE = "inside"
"""The new document is a part of the earlier one, such as one letter of a stack."""
KIND_MORE = "more"
"""The new document holds everything of the earlier one and more."""

_WORD = re.compile(r"[^\W\d_]{2,}")
#: Digits with the separators of dates, amounts and long numbers between them, but without spaces.
_NUMBER = re.compile(r"\d(?:[\d.,/:-]*\d)?")
_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("januar", "january", "jan", "jänner"),
            ("februar", "february", "feb"),
            ("märz", "march", "mar", "maerz", "mrz"),
            ("april", "apr"),
            ("mai", "may"),
            ("juni", "june", "jun"),
            ("juli", "july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("oktober", "october", "okt", "oct"),
            ("november", "nov"),
            ("dezember", "december", "dez", "dec"),
        ),
        start=1,
    )
    for name in names
}
_WRITTEN_DATE = re.compile(r"\b(\d{1,2})\.?\s{0,3}([^\W\d_]{3,9})\.?\s{1,3}(\d{4})\b")
_MONTH = re.compile(r"\b([^\W\d_]{3,9})\.?\s{1,3}(\d{4})\b")
_DATE = re.compile(r"\b(\d{1,2})[.,/]\s?(\d{1,2})[.,/]\s?(\d{4}|\d{2})\b|\b(\d{4})-(\d{2})-(\d{2})\b")
_AMOUNT = re.compile(r"(?<![\d.,])(\d{1,3}(?:[.,' ]\d{3})+|\d+)[.,](\d{2})(?![\d]|[.,]\d)")


@dataclass(frozen=True)
class Content:
    """What is known about one document."""

    text: str
    day: date | None = None
    references: tuple[str, ...] = ()
    amounts: tuple[int, ...] = ()
    sender: str = ""
    pages: int | None = None


@dataclass(frozen=True)
class Fact:
    """One detail in both documents. ``verdict`` is one of SAME, SIMILAR, DIFFERENT or UNKNOWN."""

    key: str
    new: str
    old: str
    verdict: str


@dataclass(frozen=True)
class Comparison:
    """The result: ``percent`` is how sure it is that the new document is there already."""

    percent: int
    kind: str
    facts: tuple[Fact, ...] = field(default=())
    #: Share of the words and of the numbers of the new document that the earlier one has as well, 0 to 100.
    #: ``None`` for documents that were compared by their look alone.
    words: int | None = 0
    numbers: int | None = None
    #: The other way round: how much of the earlier document is in the new one.
    words_back: int | None = 0


def plain(text: str) -> str:
    """Return *text* in lower case, with one spelling for every letter."""
    return unicodedata.normalize("NFKC", text[:MAX_TEXT]).lower()


def _digits(text: str) -> str:
    return "".join(filter(str.isdigit, text))


def numbers_in(text: str) -> set[str]:
    """Return the numbers of at least three digits in a :func:`plain` text, without their separators."""
    return {found for match in _NUMBER.finditer(text) if len(found := _digits(match.group())) >= 3}


def months_in(text: str) -> set[str]:
    """Return the months written with their name and year in a :func:`plain` text, such as ``july 2024``."""
    return {f"{year}/{_MONTHS[name]}" for name, year in _MONTH.findall(text) if name in _MONTHS}


def days_in(text: str) -> set[date]:
    """Return the calendar dates in a :func:`plain` text."""
    found = set()
    for match in _DATE.finditer(text):
        day, month, year, *iso = match.groups()
        _add_day(found, *((year, month, day) if year else iso))
    for day, name, year in _WRITTEN_DATE.findall(text):
        if name in _MONTHS:
            _add_day(found, year, _MONTHS[name], day)
    return found


def _add_day(found: set[date], year: str | int, month: str | int, day: str | int) -> None:
    number = int(year)
    try:
        found.add(date(number + 2000 if number < 100 else number, int(month), int(day)))
    except ValueError:
        return


def amounts_in(text: str) -> set[int]:
    """Return the amounts with two decimals in a :func:`plain` text, in cents."""
    return {int(_digits(whole) + cents) for whole, cents in _AMOUNT.findall(text) if len(whole) < 15}


def search_keys(text: str) -> set[int]:
    """Return the keys under which a document is found again.

    The smallest hashes of its pairs of words are a fair sample: two texts that share most pairs share most of these as
    well. Long numbers come on top; one of them in common is often enough to find an invoice whose text is hard to read.
    """
    low = plain(text)
    words = _WORD.findall(low)
    pairs = {zlib.crc32(f"{one} {two}".encode()) for one, two in zip(words, words[1:], strict=False)}
    numbers = {zlib.crc32(one.encode()) for one in numbers_in(low) if len(one) >= _KEY_DIGITS}
    return set(sorted(pairs)[:WORD_KEYS]) | {_NUMBER_KEY_BASE + one for one in sorted(numbers)[:NUMBER_KEYS]}


def has_text(text: str | None) -> bool:
    """Whether there is enough text to compare."""
    return sum(map(str.isalnum, (text or "")[:5000])) >= MIN_TEXT


def compare_looks(look: float) -> Comparison:
    """Say how sure it is that two documents without text are the same, from how much their pages look alike."""
    sure = ASK_FROM + (99 - ASK_FROM) * (look - _SAME_LOOK) / (1 - _SAME_LOOK)
    below = ASK_FROM * look / _SAME_LOOK - 1
    percent = sure if look >= _SAME_LOOK else max(0.0, below)
    return Comparison(percent=min(99, round(percent)), kind=KIND_SAME, words=None, words_back=None)


# ---------------------------------------------------------------------------
# Comparing
# ---------------------------------------------------------------------------


class _Side:
    """One document, prepared for the comparison."""

    def __init__(self, content: Content) -> None:
        self.content = content
        low = plain(content.text)
        self.words = Counter(_WORD.findall(low))
        stream = "".join(filter(str.isalnum, low))
        self.shingles = {stream[i : i + _SHINGLE] for i in range(max(0, len(stream) - _SHINGLE + 1))}
        self.numbers = numbers_in(low)
        self.months = months_in(low)
        self.days = days_in(low) | ({content.day} if content.day else set())
        self.amounts = amounts_in(low)
        #: All digits in reading order: a number that one scan shows in groups is found in the other as well.
        self.digits = _digits(low)
        self.stream = stream


def _share(part: float, whole: float) -> float:
    return part / whole if whole else 0.0


def _near(one: str, others: Iterable[str]) -> bool:
    """Whether *others* hold the same number with a single digit read differently."""
    return any(len(other) == len(one) and sum(a != b for a, b in zip(one, other, strict=True)) == 1 for other in others)


def _numbers_share(new: _Side, old: _Side) -> tuple[float, float]:
    """Return how many of the numbers of *new* are in *old*, long ones counting more, and how much there was to compare."""
    total = found = 0.0
    by_length: dict[int, list[str]] = {}
    for number in old.numbers:
        by_length.setdefault(len(number), []).append(number)
    for number in new.numbers:
        weight = min(len(number), 8) / 8
        total += weight
        if number in old.numbers or (len(number) >= _KEY_DIGITS and number in old.digits):
            found += weight
        elif len(number) >= 6 and _near(number, by_length.get(len(number), ())):
            found += weight / 2
    # "July 2024" is as good as a date, and often the only difference between two statements.
    total += len(new.months)
    found += sum(1.0 for month in new.months if month in old.months)
    return _share(found, total), total


def _day_fact(new: _Side, old: _Side) -> Fact:
    ours, theirs = new.content.day, old.content.day
    verdict = UNKNOWN
    if ours and theirs:
        crossed = ours in old.days or theirs in new.days
        verdict = SAME if ours == theirs else SIMILAR if crossed else DIFFERENT
    return Fact("date", ours.isoformat() if ours else "", theirs.isoformat() if theirs else "", verdict)


def _compact(value: str) -> str:
    return "".join(filter(str.isalnum, value.lower()))


def _references(content: Content) -> list[str]:
    """Return the numbers of a letter one by one; the AI often puts several into one field."""
    single = (part.strip() for value in content.references for part in re.split(r"[;,|]|\s/\s", value))
    return [value for value in single if len(_digits(value)) >= 3]


def _reference_fact(new: _Side, old: _Side) -> Fact:
    """Compare the numbers of the letters, such as an invoice number; in the text when a detail is missing."""
    ours, theirs = _references(new.content), _references(old.content)
    first, second = (ours or [""])[0], (theirs or [""])[0]
    known = {_compact(value) for value in theirs}
    for value in ours:
        if _compact(value) in known:
            return Fact("reference", value, value, SAME)
    # Each letter may name several numbers, and the AI picks one of them. Only if each has the number of the other are
    # they the same: a second bill often names the first one.
    found = [value for value in ours if _compact(value) in old.stream]
    found_back = [value for value in theirs if _compact(value) in new.stream]
    if (found or not ours) and (found_back or not theirs) and (found or found_back):
        value = (found or found_back)[0]
        return Fact("reference", value, value, SAME)
    if not ours or not theirs:
        return Fact("reference", first, second, UNKNOWN)
    near = any(_near(_compact(one), known) for one in ours)
    return Fact("reference", first, second, SIMILAR if near or found or found_back else DIFFERENT)


def _money(cents: int | None) -> str:
    return "" if cents is None else str(cents)


def _amount_fact(new: _Side, old: _Side) -> Fact:
    """Compare the largest amount, which is the total on nearly every bill."""
    ours = max((abs(one) for one in new.content.amounts if one), default=max(new.amounts, default=None))
    theirs = max((abs(one) for one in old.content.amounts if one), default=max(old.amounts, default=None))
    verdict = UNKNOWN
    if ours is not None and theirs is not None:
        same = ours == theirs
        crossed = ours in old.amounts or theirs in new.amounts
        verdict = SAME if same else SIMILAR if crossed else DIFFERENT
    return Fact("amount", _money(ours), _money(theirs), verdict)


_NO_SENDER = {"unknown", "unbekannt", "none", "n/a", "-"}


def _sender_fact(new: _Side, old: _Side) -> Fact:
    ours, theirs = (
        "" if side.content.sender.strip().lower() in _NO_SENDER else side.content.sender for side in (new, old)
    )
    first, second = _compact(ours), _compact(theirs)
    verdict = UNKNOWN
    if first and second:
        if first in second or second in first:
            verdict = SAME
        elif first in old.stream or second in new.stream:
            verdict = SIMILAR
        else:
            verdict = DIFFERENT
    return Fact("sender", ours, theirs, verdict)


#: With so many numbers (weighed by their length) their share says all it can.
_ENOUGH_NUMBERS = 4.0
#: What each detail adds to or takes from the certainty, on the scale of the logistic function.
_WEIGHTS = {
    "date": {SAME: 0.9, SIMILAR: -0.5, DIFFERENT: -4.0},
    "reference": {SAME: 1.2, SIMILAR: -3.0, DIFFERENT: -5.0},
    "amount": {SAME: 0.9, SIMILAR: 0.0, DIFFERENT: -2.5},
    "sender": {SAME: 0.3, SIMILAR: 0.0, DIFFERENT: -0.5},
}


def _certainty(text: float, numbers: tuple[float, float], facts: Sequence[Fact], look: float | None) -> float:
    share, amount = numbers
    enough = min(1.0, amount / _ENOUGH_NUMBERS)
    score = -5.0 + 7.5 * text + enough * 4.0 * (share - 0.5)
    # Words and numbers of one letter are read equally well. Numbers that are missing although the words are all there
    # mean a form that was filled in anew, such as the bill of the next month.
    score -= enough * 9.0 * max(0.0, text - share - 0.05)
    score += sum(_WEIGHTS[fact.key].get(fact.verdict, 0.0) for fact in facts)
    if look is not None:
        # Two bills of one company look alike as well, up to about 0.8.
        score += 10.0 * max(0.0, look - 0.85)
    return 1 / (1 + math.exp(-score))


def compare(new: Content, old: Content, look: float | None = None) -> Comparison:
    """Say how sure it is that the content of *new* is in *old* already.

    *look* is how much the pages look alike, 0 to 1, when that was measured. It only ever speaks for a duplicate: a
    photo of a letter looks different from its scan.
    """
    ours, theirs = _Side(new), _Side(old)
    common = len(ours.shingles & theirs.shingles)
    there, back = _share(common, len(ours.shingles)), _share(common, len(theirs.shingles))
    numbers, numbers_back = _numbers_share(ours, theirs), _numbers_share(theirs, ours)
    facts = (
        _reference_fact(ours, theirs),
        _day_fact(ours, theirs),
        _amount_fact(ours, theirs),
        _sender_fact(ours, theirs),
    )
    forward = _certainty(there, numbers, facts, look)
    backward = _certainty(back, numbers_back, facts, look)
    shared_words = sum((ours.words & theirs.words).values())
    kind, best = KIND_SAME, forward
    longer = _share(len(ours.shingles), len(theirs.shingles))
    if longer > 1.5 and backward > forward:
        # The earlier one is in here, next to something new: worth a question, as long as that is not most of it.
        kind, best = KIND_MORE, backward if there >= 0.3 else 0.0
    elif longer < 0.67:
        kind = KIND_INSIDE
    return Comparison(
        percent=min(99, round(100 * best)),
        kind=kind,
        facts=facts,
        words=round(100 * _share(shared_words, ours.words.total())),
        numbers=round(100 * numbers[0]) if numbers[1] >= 1 else None,
        words_back=round(100 * _share(shared_words, theirs.words.total())),
    )
