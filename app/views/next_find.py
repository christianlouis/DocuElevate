"""Search page of the new interface: every letter through one field, with one button per person (#1757)."""

from datetime import datetime, timezone
from itertools import groupby
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.services.paper_originals import find_by_number
from app.utils.feature_usage import record_use
from app.utils.letter_search import PAGE_SIZE, SHOWS, find_letters, period
from app.utils.tribe_people import tribe_people
from app.utils.user_scope import get_current_owner_id
from app.views.base import render_next_page

FIND_PATH = "/files"
OWN_PARAMETERS = {"search", "person", "page", "show"}
"""Everything else in the address is a filter that only the classic list has."""


def _context(db: Session, request: Request) -> dict[str, Any]:
    owner_id = get_current_owner_id(request)
    people = tribe_people(db, owner_id)
    search = " ".join(request.query_params.get("search", "").split())
    if search and "page" not in request.query_params:
        record_use("search")
    # Only people of the user's own Tribes can be chosen; anybody else in the address is ignored.
    wanted = request.query_params.get("person")
    person = next((one for one in people if one.user_id and one.user_id == wanted), None)
    page = request.query_params.get("page", "1")
    show = request.query_params.get("show", "")
    show = show if show in SHOWS else ""
    result = find_letters(db, request, people, search, person, int(page) if page.isdecimal() else 1, show)
    today = datetime.now(timezone.utc).date()

    def address(**changes: Any) -> str:
        values = {"search": search, "person": person.user_id if person else "", "show": show, **changes}
        query = urlencode({key: value for key, value in values.items() if value})
        return f"{FIND_PATH}?{query}" if query else FIND_PATH

    return {
        "me": people[0],
        "people": people if len(people) > 1 else [],
        "person": person,
        "search": search,
        "show": show,
        # Sharing needs a second person. A choice without letters is left out, unless it is the current one.
        "shows": [one for one in SHOWS if result.counts[one] or one == show],
        "result": result,
        "papers": find_by_number(db, request, search),
        "groups": [(key, list(rows)) for key, rows in groupby(result.letters, lambda row: period(row.arrived, today))],
        "first": (result.page - 1) * PAGE_SIZE + 1,
        "address": address,
    }


def next_find_page(request: Request, db: Session) -> Response | None:
    """Return the search page, or ``None`` for the classic interface and for filters that only the classic list has."""
    if set(request.query_params) - OWN_PARAMETERS:
        return None
    return render_next_page(request, "find.html", lambda: _context(db, request), db)
