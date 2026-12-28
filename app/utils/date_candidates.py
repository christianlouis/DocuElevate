"""Find the days in a document's text that could be its date, each with what the text says about it.

Used where no trustworthy date was found: the person gets suggestions instead of an empty field. Nothing here is
stored, and nothing calls the AI. Dates of birth, deadlines, periods and days in the future are left out, because they
never say when a document was written.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

from app.utils.i18n import format_date, translate
from app.utils.postage import find_postage

ISSUED = "issued"
RECEIVED = "received"
SENT = "sent"
PRINTED = "printed"
SAMPLED = "sampled"
POSTMARK = "postmark"
OTHER = "other"

MAX_CANDIDATES = 4
MAX_QUOTE = 80
#: Longer texts are searched at the start and at the end only: that is where a date of the document stands.
_MAX_TEXT = 40_000
_MIN_YEAR = 1950
#: How far before a date the word that explains it may stand.
_LABEL_REACH = 40

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            "januar jan january jänner",
            "februar feb february",
            "märz mär maerz mrz march mar",
            "april apr",
            "mai may",
            "juni jun june",
            "juli jul july",
            "august aug",
            "september sep sept",
            "oktober okt october oct",
            "november nov",
            "dezember dez december dec",
        ),
        start=1,
    )
    for name in names.split()
}
_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_RE = re.compile(
    r"(?<![\d.,/-])(?:"
    r"(?P<iso_y>\d{4})-(?P<iso_m>\d{2})-(?P<iso_d>\d{2})"
    r"|(?P<d>\d{1,2})(?P<sep>[./-]) ?(?P<m>\d{1,2})(?P=sep) ?(?P<y>\d{4}|\d{2})"
    rf"|(?P<dn>\d{{1,2}})(?:\.|st|nd|rd|th)? ?(?P<mn>{_NAMES})\.?,? (?P<yn>\d{{4}})"
    rf"|(?P<mu>{_NAMES})\.? (?P<du>\d{{1,2}})(?:st|nd|rd|th)?,? (?P<yu>\d{{4}})"
    r")(?![\d/-]|[.,]\d)",
    re.IGNORECASE,
)

_BIRTH_RE = re.compile(r"\bgeb(?:\.|oren|\b)|geburt|\bborn\b|\bbirth|\bd\.?o\.?b\b|\*\s*$", re.IGNORECASE)
# Deadlines, validity and periods: "bis" and "until" end a period, "vom … bis" and "from … to" start one.
_NOT_THE_DATE_RE = re.compile(
    r"fällig|faellig|zahlbar|spätestens|\bbis\b|gültig|gueltig|\bab\b|\bfrist|ablauf|zeitraum|termin|"
    r"\bdue\b|\buntil\b|\bvalid|expir|deadline|\bperiod|appointment",
    re.IGNORECASE,
)
_RANGE_AFTER_RE = re.compile(r"^\s*(?:-|–|—|\bbis\b|\bto\b|\buntil\b)\s*\d", re.IGNORECASE)
_RANGE_BEFORE_RE = re.compile(r"\d\s*(?:-|–|—|\bto\b)\s*$", re.IGNORECASE)
# The word closest to the date decides, so "Eingang: 04.11.2026 Druck: 05.11.2026" gives each its own meaning.
_LABELS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (RECEIVED, re.compile(r"eingang|eingegangen|\breceived|\breceipt", re.IGNORECASE)),
    (SENT, re.compile(r"ausgang|versand|versendet|abgesandt|\bsent\b|dispatch|shipped", re.IGNORECASE)),
    (PRINTED, re.compile(r"druck|\bprinted|print date", re.IGNORECASE)),
    (SAMPLED, re.compile(r"entnahme|entnommen|abnahme|\bsampled|\bcollected|collection date", re.IGNORECASE)),
    (
        ISSUED,
        re.compile(
            r"datum|\bdate\b|\bdated\b|\bvom\b|\bden\b|ausgestellt|ausstellung|erstellt|\bstand\b|\bissued",
            re.IGNORECASE,
        ),
    ),
)
_ORDER = (ISSUED, PRINTED, SENT, POSTMARK, RECEIVED, SAMPLED, OTHER)


@dataclass(frozen=True)
class DateCandidate:
    """One day that could be the date of the document."""

    day: dt.date
    #: One of the constants of this module, e.g. ``received``.
    kind: str
    #: The place in the text, on one line.
    quote: str


def _day(match: re.Match[str]) -> dt.date | None:
    parts = match.groupdict()
    if parts["iso_y"]:
        year, month, day = parts["iso_y"], int(parts["iso_m"]), int(parts["iso_d"])
    elif parts["y"]:
        year, month, day = parts["y"], int(parts["m"]), int(parts["d"])
        if parts["sep"] == "/" and month > 12:  # 11/25/2026
            month, day = day, month
    elif parts["yn"]:
        year, month, day = parts["yn"], _MONTHS[parts["mn"].lower()], int(parts["dn"])
    else:
        year, month, day = parts["yu"], _MONTHS[parts["mu"].lower()], int(parts["du"])
    number = int(year)
    if len(year) == 2:
        number += 2000 if number <= dt.date.today().year % 100 else 1900
    try:
        found = dt.date(number, month, day)
    except ValueError:
        return None
    return found if found.year >= _MIN_YEAR else None


def _kind(before: str) -> str:
    """Return what the words before a date say about it; the closest one wins."""
    best, position = OTHER, -1
    for kind, pattern in _LABELS:
        for match in pattern.finditer(before):
            # "Druckdatum" and "Eingangsdatum" hold two words: the specific one is listed first and starts earlier.
            joined = kind == ISSUED and position >= 0 and re.fullmatch(r"\w*", before[position : match.start()])
            if match.start() > position and not joined:
                best, position = kind, match.start()
    return best


def _quote(line: str, start: int, end: int) -> str:
    room = max(0, MAX_QUOTE - (end - start) - 2)
    first = max(0, start - room * 2 // 3)
    last = min(len(line), end + room - (start - first))
    text = " ".join(line[first:last].split())
    return f"{'…' if first else ''}{text}{'…' if last < len(line) else ''}"


def date_candidates(text: str | None, *, today: dt.date | None = None) -> list[DateCandidate]:
    """Return the days that could be the date of the document, the most likely first and each day once."""
    text = text or ""
    if len(text) > _MAX_TEXT:
        text = f"{text[: _MAX_TEXT // 2]}\n{text[-_MAX_TEXT // 2 :]}"
    today = today or dt.date.today()
    found: dict[dt.date, tuple[int, int, DateCandidate]] = {}
    excluded: set[dt.date] = set()

    def add(day: dt.date, kind: str, quote: str, position: int) -> None:
        entry = (_ORDER.index(kind), position, DateCandidate(day, kind, quote))
        if day not in found or entry[:2] < found[day][:2]:
            found[day] = entry

    postage = find_postage(text)
    if postage is not None and postage.day <= today:
        add(postage.day, POSTMARK, postage.quote[:MAX_QUOTE], 0)

    previous = ""
    position = 0
    for line in text.splitlines():
        end_of_last = 0
        for match in _DATE_RE.finditer(line):
            position += 1
            day = _day(match)
            before = line[max(end_of_last, match.start() - _LABEL_REACH) : match.start()]
            ranged = _RANGE_BEFORE_RE.search(line[: match.start()]) or _RANGE_AFTER_RE.match(line[match.end() :])
            # A label on a line of its own explains the date that starts the next line.
            if end_of_last == 0 and not re.search(r"\w", before) and not _DATE_RE.search(previous):
                before = f"{previous[-_LABEL_REACH:]} {before}"
            end_of_last = match.end()
            if day is None or day > today:
                continue
            if _BIRTH_RE.search(before):
                excluded.add(day)
            elif not ranged and not _NOT_THE_DATE_RE.search(before):
                add(day, _kind(before), _quote(line, match.start(), match.end()), position)
        if line.strip():
            previous = line
    ranked = sorted((entry for day, entry in found.items() if day not in excluded), key=lambda entry: entry[:2])
    return [candidate for _, _, candidate in ranked[:MAX_CANDIDATES]]


def date_suggestions(record: Any, locale: str | None = None) -> list[dict[str, str]]:
    """Return the possible dates of a stored document for a question: ``value``, ``shown``, ``meaning``, ``evidence``.

    ``evidence`` is plain text from the document and must be escaped. Nothing after the upload is suggested.
    """
    created = getattr(record, "created_at", None)
    return [
        {
            "value": one.day.isoformat(),
            "shown": format_date(one.day, locale or "en"),
            "meaning": translate(f"date_candidates.{one.kind}", locale),
            "evidence": one.quote,
        }
        for one in date_candidates(getattr(record, "ocr_text", None), today=created.date() if created else None)
    ]
