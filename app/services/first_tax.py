"""Help with the first tax return of one's own (#2143): what is there, until when, and whether the expenses count.

It sorts and computes, it gives no advice. Sources, read on 2027-01-01:

* Days: https://www.finanzamt.nrw.de/steuerinfos/weitere-themen/steuererklaerung/abgabepflichten-und-fristen
* Amounts: https://www.lohnsteuer-kompakt.de/steuerwissen/steuererklaerung-2026-das-ist-neu/
* Who has to hand one in: https://www.gesetze-im-internet.de/estg/__46.html
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.services import own_dates
from app.utils.tax_folder import person_key, visible_rows

#: Cents per year of income: the flat rate for work expenses, per kilometre up to and from the 21st, per day at home
#: and the most for days at home. A year that is not here has no calculator.
RATES: dict[int, dict[str, int]] = {
    2023: {"flat": 123000, "near": 30, "far": 38, "home": 600, "home_most": 126000},
    2024: {"flat": 123000, "near": 30, "far": 38, "home": 600, "home_most": 126000},
    2025: {"flat": 123000, "near": 30, "far": 38, "home": 600, "home_most": 126000},
    2026: {"flat": 123000, "near": 38, "far": 38, "home": 600, "home_most": 126000},
}
#: What the page looks for, by the keys of :mod:`app.utils.tax_categories`.
PAPERS = ("wage_statement", "work_expenses", "insurance_pension", "health", "donations")
REQUIRED, VOLUNTARY = "required", "voluntary"


def deadline(year: int, kind: str) -> dt.date:
    """Return the last day for the return of *year*, without a tax adviser.

    Who has to hand one in has until 31 July of the next year, or the Monday after when that is a weekend. Everybody
    else has four years.
    """
    if kind == VOLUNTARY:
        return dt.date(year + 4, 12, 31)
    day = dt.date(year + 1, 7, 31)
    return day + dt.timedelta(days=max(0, 7 - day.weekday()) if day.weekday() >= 5 else 0)


def papers(db: Session, request: Request, owner_id: str | None, year: int) -> list[dict[str, Any]]:
    """Return how many of the person's own letters there are for each group."""
    mine = person_key(owner_id)
    counts = dict.fromkeys(PAPERS, 0)
    for item, _record in visible_rows(db, owner_id, request, years=(year,)):
        if item.status != "rejected" and item.category in counts and person_key(item.person_owner_id) in (mine, ""):
            counts[str(item.category)] += 1
    return [{"key": key, "count": count} for key, count in counts.items()]


def reminder(db: Session, owner_id: str, year: int) -> dt.date | None:
    """Return the day the person wants to be reminded of."""
    row = own_dates.find(db, owner_id, f"{own_dates.TAX}:{year}")
    return row.due_date if row is not None and row.status == "open" else None


def remind(db: Session, owner_id: str, year: int, kind: str | None) -> dt.date | None:
    """Put the last day under "What is coming up", or take it away. The caller commits."""
    ref = f"{own_dates.TAX}:{year}"
    if kind is None:
        own_dates.drop(db, owner_id, ref)
        return None
    row = own_dates.put(db, owner_id, own_dates.TAX, ref, deadline(year, kind), str(year))
    own_dates.set_status(row, "open")
    return row.due_date
