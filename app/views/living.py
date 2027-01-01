"""Pages for the letters of an own flat: a new price, the utility statement, receipts, important papers (#2147)."""

import datetime as dt
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.api.letters import own_document
from app.api.reply_drafts import author
from app.database import get_db
from app.models import FileRecord
from app.services import papers, price_increase, purchases, utility_statement
from app.utils import letter_details
from app.utils.features import feature_enabled, require_feature
from app.utils.i18n import detect_language
from app.utils.money import shown_money
from app.utils.protection import document_date
from app.utils.ui_interface import show_new_page
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, render_next_page, require_login

router = APIRouter()
DATES = [Depends(require_feature("tax_and_deadlines"))]


def _page(request: Request, db: Session, name: str, build: Any, classic: str) -> Response:
    show_new_page(request)
    return render_next_page(request, name, build, db) or RedirectResponse(classic, status_code=302)


@router.get("/files/{file_id}/price", include_in_schema=False, dependencies=DATES)
@require_login
def price_page(request: Request, file_id: int, db: Session = Depends(get_db)) -> Response:
    """Explain the new price that a letter announces."""
    author(request)
    record = own_document(request, db, file_id)
    change = price_increase.of_letter(db, record)
    if change is None:
        raise HTTPException(status_code=404, detail="No new price in this letter")
    language = detect_language(request)

    def build() -> dict[str, Any]:
        def money(cents: int | None) -> str:
            return "" if cents is None else shown_money(abs(cents), change.currency, language)

        contract = change.contract
        runs = contract is not None and contract.status == "active" and contract.cancelled_on is None
        return {
            "file": record,
            "change": change,
            "old": money(change.old_cents),
            "new": money(change.new_cents),
            "year": money(change.year_cents),
            "law": price_increase.LAWS.get(change.category),
            "can_cancel": runs and change.category != "home",
            "can_take": runs and contract is not None and contract.price_cents != change.new_cents and bool(change.old_cents),
            "today": dt.date.today(),
        }  # fmt: skip

    return _page(request, db, "price_change.html", build, f"/files/{file_id}")


@router.get("/files/{file_id}/statement", include_in_schema=False, dependencies=DATES)
@require_login
def statement_page(request: Request, file_id: int, db: Session = Depends(get_db)) -> Response:
    """Help to check a statement of utility costs."""
    author(request)
    record = own_document(request, db, file_id)
    if not utility_statement.is_statement(record):
        raise HTTPException(status_code=404, detail="Not a utility statement")
    language = detect_language(request)

    def build() -> dict[str, Any]:
        span, day = utility_statement.span_of(record), utility_statement.letter_day(record)
        now, earlier = utility_statement.stored(record), utility_statement.before(db, record)
        old = utility_statement.stored(earlier) if earlier is not None else None
        rows = utility_statement.compare(now, old) if now else []
        return {
            "file": record,
            "span": span,
            "letter_day": day,
            "days": utility_statement.days(span, day),
            "rows": rows,
            "odd": [row["name"] for row in rows if row["odd"]],
            "sums": utility_statement.sums(now) if now else None,
            "earlier": earlier,
            "earlier_read": old is not None,
            "can_read": letter_details.possible(db, record),
            "money": lambda cents: shown_money(cents, "EUR", language),
            "law": utility_statement.LAW,
            "law_costs": utility_statement.LAW_COSTS,
            "today": dt.date.today(),
        }

    return _page(request, db, "statement.html", build, f"/files/{file_id}")


@router.get("/purchases", include_in_schema=False)
@require_login
def purchases_page(request: Request, search: str = "", file: int | None = None, db: Session = Depends(get_db)) -> Response:  # fmt: skip
    """Find the receipt of something that broke, by words or opened from the receipt itself."""
    author(request)
    owner_id, words = get_current_owner_id(request), " ".join(search.split())[:200]
    record: FileRecord | None = own_document(request, db, file) if file is not None else None

    def build() -> dict[str, Any]:
        if record is not None:
            found = [purchases.of_record(db, record, owner_id)]
        else:
            found = purchases.find(db, request, owner_id, words) if words else []
        return {"search": words, "one": record, "found": found, "law": purchases.LAW, "today": dt.date.today()}

    return _page(request, db, "purchases.html", build, "/files")


@router.get("/papers", include_in_schema=False)
@require_login
def papers_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show the important papers of the signed-in person."""
    author(request)
    return _page(
        request,
        db,
        "papers.html",
        lambda: {
            "groups": papers.groups(db, request, get_current_owner_id(request)),
            "day_of": lambda letter: document_date(letter) or letter.created_at,
            "emergency": feature_enabled("emergency_folder"),
        },
        "/files",
    )
