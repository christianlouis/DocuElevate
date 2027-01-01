"""Deadlines that start when a letter counts as delivered (#1942): the AI reads the rule, this module counts.

Only one rule is known: the objection to a German tax assessment. The laws, read on 2027-01-01:

* Delivery: fourth day after posting, the third for letters posted until 2024-12-31.
  https://www.gesetze-im-internet.de/ao_1977/__122.html (§ 122 (2) AO),
  https://datenbank.nwb.de/Dokument/1059191/ (when the fourth day began)
* One month from delivery: https://www.gesetze-im-internet.de/ao_1977/__355.html (§ 355 (1) AO)
* The month ends on the day with the same number, else on the last day of the month:
  https://www.gesetze-im-internet.de/bgb/__188.html (§ 188 (2) and (3) BGB, through § 108 (1) AO)
* A day on a Saturday, Sunday or public holiday moves to the next working day, for the delivery as well as for the end:
  https://www.gesetze-im-internet.de/ao_1977/__108.html (§ 108 (3) AO)

Nothing tells in which federal state a holiday has to count. So only holidays of all of Germany move a day, which gives
the earlier date, and the steps name the states where the deadline can end later. Every doubt ends without a date.
"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import re
from dataclasses import dataclass
from typing import Any

from app.config import settings
from app.utils.letter_reading import find_objection_note
from app.utils.metadata_prompt import contains_date, filename_date

TAX_OBJECTION = "tax_objection"
UNKNOWN = "unknown"
#: A letter older than this gets no entry without a date: its deadline is over, and nobody could tick it off by date.
OLD_AFTER_DAYS = 90
_FOUR_DAYS_SINCE = dt.date(2025, 1, 1)

_DELIVERY = re.compile(
    r"bekannt\s?gabe|bekannt\s?gegeben|zustellung|zugestellt|zugang|erhalt|empfang|receipt|delivery", re.I
)
_NOTIFIED = re.compile(r"bekannt\s?gabe|bekannt\s?gegeben", re.I)
_ONE_MONTH = re.compile(r"\b(?:eines|einem|1)\s+monat", re.I)
_OBJECT = re.compile(r"\beinspr(?:uch|üche)|\banfecht|\bangefochten", re.I)
_TAX_OFFICE = re.compile(r"\bfinanzamt|bundeszentralamt für steuern", re.I)
#: Letters of a tax office that are no assessment, or that arrive in another way than by ordinary post.
_OTHER = re.compile(
    r"einspruchsentscheidung|mahnung|vollstreckung|erinnerung|bu(?:ß|ss)geld|strafbefehl"
    r"|zustellungsurkunde|postzustellung|förmlich\w* zu(?:gestellt|stellung)|einschreiben",
    re.I,
)


@dataclass(frozen=True)
class Basis:
    """How a date came about. Only this module makes one, so that an answer of the AI can never bring its own."""

    rule: str
    posted_on: dt.date | None = None

    def dump(self) -> str:
        """Return the text for ``document_facts.basis``."""
        return json.dumps({"rule": self.rule, "posted_on": self.posted_on.isoformat() if self.posted_on else None})


def load(value: str | None) -> Basis | None:
    """Read back what :meth:`Basis.dump` wrote."""
    try:
        data = json.loads(value or "")
        posted = data.get("posted_on")
        return Basis(data["rule"], dt.date.fromisoformat(posted) if posted else None)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Holidays
# ---------------------------------------------------------------------------


def _easter(year: int) -> dt.date:
    """Return Easter Sunday of the Gregorian calendar (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return dt.date(year, month, day + 1)


def is_working_day(day: dt.date) -> bool:
    """Whether *day* is neither on a weekend nor a holiday in all of Germany."""
    if day.weekday() >= 5 or (day.month, day.day) in {(1, 1), (5, 1), (10, 3), (12, 25), (12, 26)}:
        return False
    # Good Friday, Easter Monday, Ascension Day, Whit Monday
    return (day - _easter(day.year)).days not in {-2, 1, 39, 50}


_BY_DATE = {
    (1, 6): ("Baden-Württemberg", "Bayern", "Sachsen-Anhalt"),
    (3, 8): ("Berlin", "Mecklenburg-Vorpommern"),
    (8, 8): ("Bayern",),
    (8, 15): ("Bayern", "Saarland"),
    (9, 20): ("Thüringen",),
    (10, 31): (
        "Brandenburg", "Bremen", "Hamburg", "Mecklenburg-Vorpommern", "Niedersachsen", "Sachsen", "Sachsen-Anhalt",
        "Schleswig-Holstein", "Thüringen",
    ),
    (11, 1): ("Baden-Württemberg", "Bayern", "Nordrhein-Westfalen", "Rheinland-Pfalz", "Saarland"),
}  # fmt: skip
_CORPUS_CHRISTI = (
    "Baden-Württemberg", "Bayern", "Hessen", "Nordrhein-Westfalen", "Rheinland-Pfalz", "Saarland", "Sachsen", "Thüringen",
)  # fmt: skip


def regional_holiday(day: dt.date) -> tuple[str, ...]:
    """Return the federal states where *day* is a public holiday, at least in some places, but not in all of Germany."""
    if (day - _easter(day.year)).days == 60:
        return _CORPUS_CHRISTI
    # Day of Repentance: the Wednesday before 23 November
    if day.month == 11 and 16 <= day.day <= 22 and day.weekday() == 2:
        return ("Sachsen",)
    return _BY_DATE.get((day.month, day.day), ())


# ---------------------------------------------------------------------------
# Counting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Calculation:
    """Every step from the posting to the last day."""

    posted_on: dt.date
    days: int
    fiction: dt.date
    delivered_on: dt.date
    month_end: dt.date
    ends_on: dt.date
    later_in: tuple[tuple[dt.date, tuple[str, ...]], ...]


def _working_day(day: dt.date) -> dt.date:
    while not is_working_day(day):
        day += dt.timedelta(days=1)
    return day


def _month_later(day: dt.date) -> dt.date:
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return dt.date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def tax_objection(posted_on: dt.date) -> Calculation:
    """Return the last day to object to a German tax assessment that was posted on *posted_on*."""
    days = 4 if posted_on >= _FOUR_DAYS_SINCE else 3
    fiction = posted_on + dt.timedelta(days=days)
    delivered = _working_day(fiction)
    month_end = _month_later(delivered)
    ends = _working_day(month_end)
    later = tuple((day, regional_holiday(day)) for day in (delivered, ends) if regional_holiday(day))
    return Calculation(posted_on, days, fiction, delivered, month_end, ends, later)


# ---------------------------------------------------------------------------
# The answer of the AI
# ---------------------------------------------------------------------------


def _letter_date(metadata: dict[str, Any], text: str) -> dt.date | None:
    """Return the date of the letter when the letter really states it."""
    for value in (metadata.get("date"), metadata.get("document_date"), metadata.get("filename")):
        iso = filename_date(value) if isinstance(value, str) else None
        if iso and contains_date(iso, text):
            return dt.date.fromisoformat(iso)
    return None


def _squeeze(value: str) -> str:
    return " ".join(value.split()).casefold()


def _objects_to_tax(metadata: dict[str, Any], text: str, evidence: str) -> bool:
    """Whether the letter itself says what the rule needs: a tax assessment, an objection, one month, notification."""
    sender = f"{metadata.get('absender') or ''} {metadata.get('correspondent') or ''}"
    head = f"{metadata.get('title') or ''}\n{text[:1500]}"
    if not _TAX_OFFICE.search(sender) or "bescheid" not in head.lower() or _OTHER.search(head):
        return False
    said = evidence if _squeeze(evidence) in _squeeze(text) else ""
    if not _NOTIFIED.search(said):
        return False
    note = f"{said}\n{find_objection_note(text)}"
    return bool(_OBJECT.search(note) and _ONE_MONTH.search(said) and not _OTHER.search(note))


def settle(raw: Any, metadata: dict[str, Any], text: str, today: dt.date | None = None) -> Any:
    """Return the facts of an answer with the deadlines that start with the delivery counted here, not by the AI.

    A date printed in the letter stays. Any other deadline that starts with the delivery gets the date of a known rule or
    none at all. Without ``DEADLINE_RULES_ENABLED`` the prompt never asks for a rule, and this is not called.
    """
    if not isinstance(raw, list):
        return raw
    today = today or dt.date.today()
    posted = _letter_date(metadata, text)
    settled = []
    for item in raw:
        if not isinstance(item, dict) or item.get("kind") != "deadline":
            settled.append(item)
            continue
        evidence = item["evidence"] if isinstance(item.get("evidence"), str) else ""
        due = filename_date(item["due_date"]) if isinstance(item.get("due_date"), str) else None
        rule = item.get("rule")
        if (due and contains_date(due, text)) or not (rule or _DELIVERY.search(evidence)):
            settled.append(item)
            continue
        one_month = not rule or (isinstance(rule, dict) and (rule.get("period"), rule.get("unit")) == (1, "month"))
        if posted and one_month and _objects_to_tax(metadata, text, evidence):
            date = tax_objection(posted).ends_on.isoformat()
            settled.append({**item, "due_date": date, "basis": Basis(TAX_OBJECTION, posted)})
        elif posted is None or (today - posted).days <= OLD_AFTER_DAYS:
            settled.append({**item, "due_date": None, "basis": Basis(UNKNOWN)})
    return settled


def settle_if_enabled(raw: Any, metadata: dict[str, Any], text: str) -> Any:
    """Apply :func:`settle` when the operator switched the rules on."""
    return settle(raw, metadata, text) if settings.deadline_rules_enabled else raw


def steps(value: str | None) -> list[tuple[str, dict[str, Any]]]:
    """Return the calculation behind a stored date as keys of texts with their values, for the page of the letter."""
    basis = load(value)
    if basis is None:
        return []
    if basis.rule != TAX_OBJECTION or basis.posted_on is None:
        return [("unknown", {})]
    one = tax_objection(basis.posted_on)
    found: list[tuple[str, dict[str, Any]]] = [
        ("posted", {"date": one.posted_on}),
        ("delivered", {"date": one.fiction, "days": one.days}),
    ]
    if one.delivered_on != one.fiction:
        found.append(("moved", {"date": one.delivered_on}))
    found.append(("month", {"date": one.month_end}))
    if one.ends_on != one.month_end:
        found.append(("moved", {"date": one.ends_on}))
    found += [("region", {"date": day, "states": ", ".join(states)}) for day, states in one.later_in]
    return found
