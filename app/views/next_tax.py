"""Tax year and "what is coming up" of the new interface (#1861).

Both pages show the numbers of the classic pages: they call the same functions, and every change goes through the same
API. The template says it in words and lets the scripts ``tax.js`` and ``upcoming.js`` change things.
"""

import calendar
import datetime as dt
from collections import Counter
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FILE_SHARE_ROLE_EDITOR, Contract, FileRecord, OwnDate
from app.services import own_dates
from app.services.contract_people import monthly_costs, people_for
from app.services.missing_documents import tax_hints
from app.services.payment_matching import overview
from app.services.regular_mail import page_hints
from app.utils.i18n import detect_language, format_month
from app.utils.money import shown_money
from app.utils.tax_categories import MAX_YEAR, MIN_YEAR, categories
from app.utils.tax_folder import HOUSEHOLD, folder_for, person_key, persons_of, visible_rows, years_of
from app.utils.tax_places import choice_of, choices, names_by_key, section_of
from app.utils.tax_review import is_running
from app.utils.tribe_people import readable_name, tribe_people
from app.utils.upcoming import GROUP_ORDER, group_for, upcoming_between, upcoming_list
from app.utils.user_scope import get_current_owner_id, has_file_role
from app.views.base import render_next_page

PAGE_SIZE = 200
#: The calendar opens on the current month when an address asks for a year outside of these.
CALENDAR_YEARS = range(1900, 2200)


def _day(value: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _editable(db: Session, record: FileRecord, me: str) -> bool:
    """Return whether *me* may change what is stored about the letter; the API asks the same question."""
    if not settings.multi_user_enabled or record.owner_id == me:
        return True
    return has_file_role(record, me, db, minimum_role=FILE_SHARE_ROLE_EDITOR)


def _tax_context(request: Request, db: Session, year: int, person: str | None) -> dict[str, Any]:
    owner_id = get_current_owner_id(request)
    me = owner_id or "default"
    language = detect_language(request)
    rows = visible_rows(db, me, request)
    names = {one.user_id: one.name for one in tribe_people(db, owner_id)}
    found = persons_of(rows, me)
    others = names_by_key(db, [one["key"] for one in found])
    persons = [
        {
            **one,
            "name": others.get(one["key"], {}).get("name") or names.get(one["key"]) or readable_name(None, one["key"]),
            "association": others.get(one["key"], {}).get("association", False),
        }
        for one in found
    ]
    keys = [one["key"] for one in persons]
    person = person if person in keys else (keys[0] if keys else person_key(me))
    chosen = next((one for one in persons if one["key"] == person), None)
    building = chosen["name"] if chosen and chosen["association"] else None
    folder = folder_for(rows, year, person)
    records = {record.id: record for item, record in rows if item.tax_year == year}
    places = choices(db, owner_id)
    place_of = {
        item.id: choice_of(item, places) if places and record.owner_id == owner_id else "" for item, record in rows
    }
    editable = {file_id: _editable(db, record, me) for file_id, record in records.items()}

    def shown(item: dict[str, Any]) -> dict[str, Any]:
        cents = item["counted_cents"]
        return {
            **item,
            "day": _day(item["date"]),
            "amount": "" if cents is None else shown_money(cents, "EUR", language),
            "place": place_of[item["id"]],
            "editable": editable[item["file_id"]],
        }

    groups = []
    for group in folder["categories"]:
        by_place: dict[str, list[dict[str, Any]]] = {}  # one group per property, as the tax return asks for each one
        for item in group["items"]:
            label = section_of(group["category"], item["project_label"])
            by_place.setdefault("" if label == building else label, []).append(item)
        for label, items in sorted(by_place.items(), key=lambda one: (not one[0], one[0].casefold())):
            cents = sum(item["counted_cents"] or 0 for item in items if item["status"] == "confirmed")
            groups.append(
                {
                    "category": group["category"],
                    "place": label,
                    "count": len(items),
                    "open": sum(1 for item in items if item["status"] == "suggested"),
                    "total": shown_money(cents, "EUR", language) if cents else "",
                    "letters": [shown(item) for item in items],
                }
            )
    missing_receipts = len(overview(db, owner_id, year)["missing"]) if owner_id and person == person_key(me) else 0
    # The kinds of letters with the most open ones come first: one answer can settle them together.
    questions = [shown(item) for item in folder["to_check"] if editable[item["file_id"]]]
    alike = Counter(item["similar"] for item in questions if item["similar"])
    questions.sort(key=lambda item: (-alike[item["similar"]], item["similar"] if alike[item["similar"]] > 1 else ""))
    return {
        "year": year,
        "this_year": dt.date.today().year,
        "years": sorted({year, *years_of(rows)}, reverse=True),
        "person": person,
        "persons": persons,
        "whose": chosen,
        "places": places,
        "hints": tax_hints(db, me, rows, year, person),
        "missing_receipts": missing_receipts,
        "ready": sum(group["count"] - group["open"] for group in groups),
        "questions": questions,
        "reviewing": is_running(db, owner_id, None if person == HOUSEHOLD else person, year),
        "groups": groups,
        "categories": categories(),
    }


def tax_page(request: Request, db: Session, year: int, person: str | None) -> Response | None:
    """Return the tax page of one year and person, or ``None`` for the classic page."""
    if not MIN_YEAR <= year <= MAX_YEAR:
        return None
    return render_next_page(request, "tax.html", lambda: _tax_context(request, db, year, person), db)


def _running_contracts(db: Session, owner_id: str | None, language: str) -> dict[str, Any]:
    """Count the running contracts of *owner_id*, with their price per month."""
    owner = Contract.owner_id.is_(None) if owner_id is None else Contract.owner_id == owner_id
    contracts = db.query(Contract).filter(owner, Contract.status == "active").all()
    total = monthly_costs(contracts, people_for(db, owner_id))
    return {"count": len(contracts), "monthly": shown_money(total, "EUR", language) if total else ""}


def _show_items(items: list[dict[str, Any]], language: str) -> None:
    """Add to *items* what the page shows: days as dates and the amount in words."""
    for item in items:
        item["day"] = _day(item["due_date"])
        item["paid"] = _day(item["paid_on"])
        cents = item["amount_cents"]
        item["amount"] = "" if cents is None else shown_money(cents, item["currency"], language)


def _add_own_dates(page: dict[str, Any], rows: list[OwnDate], language: str) -> None:
    """Put dates without a letter between those from letters, all of them on the first page (#2139)."""
    today = dt.date.today()
    groups = {group["key"]: group for group in page["groups"]}
    for row in rows:
        name = group_for(row.due_date, today)
        group = groups.setdefault(name, {"key": name, "count": 0, "items": []})
        group["items"].append(own_dates.item(row, language, name))
        group["count"] += 1
    for group in groups.values():
        group["items"].sort(key=lambda one: one["due_date"] or "9999")
    page["groups"] = [groups[name] for name in GROUP_ORDER if name in groups]


def upcoming_context(request: Request, db: Session, done: bool, offset: int) -> dict[str, Any]:
    """Return what the list shows; the iPhone app shows the same."""
    owner_id = get_current_owner_id(request)
    language = detect_language(request)
    page = upcoming_list(db, request, owner_id, "done" if done else "open", limit=PAGE_SIZE, offset=offset)
    if not offset:
        _add_own_dates(page, own_dates.dates_of(db, own_dates.account(owner_id), "done" if done else "open"), language)
    _show_items([item for group in page["groups"] for item in group["items"]], language)
    return {
        "groups": page["groups"],
        "done": done,
        "offset": offset,
        "next_offset": offset + PAGE_SIZE if page["total"] > offset + PAGE_SIZE else None,
        "contracts": _running_contracts(db, owner_id, language),
        "regular": {"open": [], "ended": []} if done or offset else page_hints(db, owner_id),
    }


def upcoming_page(request: Request, db: Session, done: bool, offset: int) -> Response | None:
    """Return the list of what is coming up, or of what is done, or ``None`` for the classic page."""
    return render_next_page(request, "coming_up.html", lambda: upcoming_context(request, db, done, offset), db)


def _calendar_context(request: Request, db: Session, month: str, day: str, today: dt.date) -> dict[str, Any]:
    wanted = _day(day)
    start = _day(f"{month}-01") or wanted or today
    if start.year not in CALENDAR_YEARS:
        wanted, start = None, today
    start = start.replace(day=1)
    weeks = calendar.Calendar().monthdatescalendar(start.year, start.month)  # whole weeks, from Monday
    found = upcoming_between(db, request, get_current_owner_id(request), weeks[0][0], weeks[-1][-1], today)
    language = detect_language(request)
    account = own_dates.account(get_current_owner_id(request))
    own = own_dates.dates_of(db, account, today=today)
    for row in own:
        if weeks[0][0] <= row.due_date <= weeks[-1][-1]:
            found["items"].append(own_dates.item(row, language, group_for(row.due_date, today)))
    found["items"].sort(key=lambda one: one["due_date"])
    found["overdue"] += sum(row.due_date < min(weeks[0][0], today) for row in own)
    found["next"] = min(
        (day for day in (found["next"], *(row.due_date for row in own)) if day and day > weeks[-1][-1]), default=None
    )
    _show_items(found["items"], language)
    days: dict[dt.date, list[dict[str, Any]]] = {}
    for item in found["items"]:
        days.setdefault(item["day"], []).append(item)
    # Open on the day that was asked for, else on the next one of this month with a task, else on its first one.
    inside = [one for one in days if one.month == start.month]
    chosen = wanted if wanted in days else next((one for one in inside if one >= today), inside[0] if inside else None)
    return {
        "month": start,
        "month_name": format_month(start.year, start.month, language),
        "weeks": weeks,
        "days": days,
        "chosen": chosen,
        "today": today,
        "before": (start - dt.timedelta(days=1)).strftime("%Y-%m"),
        "after": (start + dt.timedelta(days=31)).strftime("%Y-%m"),
        "overdue": found["overdue"],
        "undated": found["undated"],
        "next_day": found["next"],
        "done": False,
    }


def calendar_page(request: Request, db: Session, month: str, day: str) -> Response | None:
    """Return one month of what is coming up as a calendar, or ``None`` for the classic page."""
    context = lambda: _calendar_context(request, db, month, day, dt.date.today())  # noqa: E731
    return render_next_page(request, "coming_up_calendar.html", context, db)
