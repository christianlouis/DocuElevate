"""The list of everything that is missing (#1948)."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.missing_documents import PAYMENT, PROPERTY, SOURCES, Entry
from app.utils.features import require_feature
from app.utils.i18n import detect_language, format_date, format_month
from app.views.base import APIRouter, render_next_page, require_login

router = APIRouter(dependencies=[Depends(require_feature("tax_and_deadlines"))])

MISSING_PATH = "/missing"
#: So many lines of one kind are open at first, the others are folded.
SHOWN = 5


def _period(entry: Entry, language: str) -> str:
    """Say in words what the period of an entry is."""
    if len(entry.period) == 7:
        return format_month(int(entry.period[:4]), int(entry.period[5:]), language)
    return entry.period if len(entry.period) == 4 else format_date(entry.since, language)


def _lines(entries: list[Entry], language: str) -> list[dict[str, Any]]:
    """Return one line per entry; the months of one account are one line together."""
    lines: dict[str, dict[str, Any]] = {}
    for entry in entries:
        line = lines.setdefault(
            entry.group or entry.key, {"entry": entry, "keys": [], "periods": [], "on_their_way": []}
        )
        if entry.uploaded:
            line["on_their_way"].append(_period(entry, language))
        else:
            line["keys"].append(entry.key)
            line["periods"].append(_period(entry, language))
    return list(lines.values())


def _context(request: Request, db: Session) -> dict[str, Any]:
    from app.api.missing_documents import entries_of

    language = detect_language(request)
    entries = entries_of(db, request)
    groups = [
        {"source": source, "lines": _lines([one for one in entries if one.source == source], language)}
        for source in SOURCES
    ]
    return {
        "groups": [group for group in groups if group["lines"]],
        "shown": SHOWN,
        # Nobody in particular sends these, or the receipt is chosen on its own page.
        "without_portal": (PROPERTY,),
        "without_there": (PAYMENT,),
    }


@router.get(MISSING_PATH, include_in_schema=False)
@require_login
def missing_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show what is missing, one line per document or account. The classic interface keeps its separate pages."""
    page = render_next_page(request, "missing.html", lambda: _context(request, db), db)
    return page or RedirectResponse("/upcoming", status_code=302)
