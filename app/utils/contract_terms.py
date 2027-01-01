"""Until when a contract has to be cancelled, computed from its terms (#2139).

A person enters the start, the minimum term, the notice period and what happens afterwards. This module turns them into
the last day on which a cancellation may arrive. It knows nothing about a single contract: the contract itself decides,
and every page that shows a date also shows the terms it comes from.

Sources, read on 2027-01-01:

* Contracts since March 2022 run on without a limit after the first term and can then be cancelled with one month's
  notice at most (§ 309 Nr. 9 BGB); insurance is excepted.
  https://www.test.de/Gesetz-fuer-faire-Verbrauchervertraege-Langlaufende-Vertraege-werden-fairer-5600636-0/
* Telephone and internet: 24 months at most, then one month's notice at any time (§ 56 TKG).
  https://www.bundesnetzagentur.de/kundenschutz-aktuell.html
* Insurance: usually three months to the end of the insurance year, which renews by a year.
  https://www.verbraucherzentrale.de/wissen/geld-versicherungen/weitere-versicherungen/versicherungsvertrag-kuendigen-wann-das-klappt-und-wie-sie-vorgehen-5442
* Withdrawal: 14 days from the conclusion for contracts made online, by phone or at the door (§ 355 BGB).
  https://www.verbraucherzentrale.de/wissen/vertraege-reklamation/kundenrechte/widerrufsbutton-seit-juni-2026-onlinevertraege-einfacher-widerrufen-118449
"""

from __future__ import annotations

import calendar
import datetime as dt
from dataclasses import dataclass

UNITS = ("day", "week", "month")
WITHDRAW_DAYS = 14
MAX_TERM_MONTHS = 600
MAX_NOTICE = 366
#: A contract whose renewals do not reach today after this many rounds has wrong terms.
_MAX_ROUNDS = 1200


@dataclass(frozen=True)
class Terms:
    """What a contract says about its end. ``renewal_months`` is ``None`` when it runs on without a limit."""

    start_date: dt.date | None
    term_months: int | None
    notice_count: int | None
    notice_unit: str | None
    renewal_months: int | None = None


@dataclass(frozen=True)
class Result:
    """``cancel_by``: the cancellation has to arrive by then. ``ends_on``: the last day of the contract after that.

    Both are ``None`` when the contract can be cancelled at any time, which ``any_time`` says.
    """

    cancel_by: dt.date | None
    ends_on: dt.date | None
    any_time: bool = False


#: What contracts of a kind usually say, as a suggestion for the form: term, notice, unit, renewal.
USUAL: dict[str, tuple[int, int, str, int | None]] = {
    "home": (0, 3, "month", None),
    "energy": (12, 1, "month", None),
    "insurance": (12, 3, "month", 12),
    "telecom": (24, 1, "month", None),
    "membership": (12, 1, "month", None),
    "subscription": (0, 1, "month", None),
}


def add_months(day: dt.date, months: int) -> dt.date:
    """Return the same day of the month *months* later, or the last day of that month when it is shorter."""
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    return dt.date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _before(free: dt.date, count: int, unit: str) -> dt.date:
    """Return the last day for a cancellation that ends the contract the day before *free*."""
    if unit == "month":
        return add_months(free, -count) - dt.timedelta(days=1)
    return free - dt.timedelta(days=count * (7 if unit == "week" else 1) + 1)


def compute(terms: Terms, today: dt.date) -> Result | None:
    """Return the next date to cancel by, or ``None`` when the terms do not say enough.

    Args:
        terms: The terms of the contract.
        today: A date before it is no longer of use; the contract has renewed since then.
    """
    if terms.notice_count is None or terms.notice_unit not in UNITS:
        return None
    if not terms.term_months:
        return Result(None, None, any_time=True)
    if terms.start_date is None:
        return None
    months = terms.term_months
    for _ in range(_MAX_ROUNDS):
        try:
            free = add_months(terms.start_date, months)
            cancel_by = _before(free, terms.notice_count, terms.notice_unit)
        except (ValueError, OverflowError):
            return None  # beyond the calendar
        if cancel_by >= today:
            return Result(cancel_by, free - dt.timedelta(days=1))
        if not terms.renewal_months:
            return Result(None, None, any_time=True)
        months += terms.renewal_months
    return None


def withdraw_until(concluded_on: dt.date | None) -> dt.date | None:
    """Return the last day to withdraw from a contract made at a distance. The earliest possible day is used."""
    return concluded_on + dt.timedelta(days=WITHDRAW_DAYS) if concluded_on else None
