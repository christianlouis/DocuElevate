"""Pages that help with a flat of one's own: a contract with its terms, the move, the first tax return (#2147)."""

import datetime as dt
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.api.reply_drafts import author, own_contract
from app.database import get_db
from app.services import first_tax, move_plan, reply_drafts
from app.utils.contract_review import CATEGORIES
from app.utils.contract_terms import USUAL, WITHDRAW_DAYS
from app.utils.contracts import MERGED, PERIOD_MONTHS
from app.utils.features import require_feature
from app.utils.ui_interface import show_new_page
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, render_next_page, require_login

router = APIRouter(dependencies=[Depends(require_feature("tax_and_deadlines"))])

#: The pages exist in the new interface only. Where that is switched off, the classic contracts page opens.
CLASSIC_PATH = "/contracts"


def _page(request: Request, db: Session, name: str, build: Any, classic: str = CLASSIC_PATH) -> Response:
    page = render_next_page(request, name, build, db)
    return page or RedirectResponse(classic, status_code=302)


@router.get("/contracts/new", include_in_schema=False)
@require_login
def new_contract(request: Request, category: str = "", db: Session = Depends(get_db)) -> Response:
    """Show the form for a contract that is in no letter."""
    show_new_page(request)
    known = category if category in CATEGORIES else ""
    return _page(request, db, "contract_terms.html", lambda: _contract_context(None, known))


@router.get("/contracts/{contract_id}/terms", include_in_schema=False)
@require_login
def contract_terms(request: Request, contract_id: int, db: Session = Depends(get_db)) -> Response:
    """Show one contract with the terms its day to cancel by comes from."""
    contract = own_contract(request, db, contract_id)
    if contract.status == MERGED:
        raise HTTPException(status_code=404, detail="Contract not found")
    show_new_page(request)
    return _page(request, db, "contract_terms.html", lambda: _contract_context(contract, str(contract.category or "")))


def _contract_context(contract: Any, category: str) -> dict[str, Any]:
    concluded = (
        contract.withdraw_until - dt.timedelta(days=WITHDRAW_DAYS) if contract and contract.withdraw_until else None
    )
    return {
        "contract": contract,
        "category": category,
        "categories": CATEGORIES,
        "periods": list(PERIOD_MONTHS),
        "usual": {key: dict(zip(("term", "count", "unit", "renewal"), one, strict=True)) for key, one in USUAL.items()},
        "concluded_on": concluded,
        "withdraw_days": WITHDRAW_DAYS,
    }


@router.get("/move", include_in_schema=False)
@require_login
def move_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show the plan for a move: the next three steps, or the question for the day."""
    owner_id = author(request)
    show_new_page(request)

    def build() -> dict[str, Any]:
        steps = move_plan.steps_of(db, owner_id)
        waiting = [step for step in steps if step["status"] == "open"]
        return {
            "day": move_plan.moving_day(db, owner_id),
            "today": dt.date.today(),
            "now": waiting[:3],
            "later": waiting[3:],
            "finished": [step for step in steps if step["status"] != "open"],
        }

    return _page(request, db, "move.html", build)


@router.get("/move/address", include_in_schema=False)
@require_login
def address_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show who has to know the new address."""
    owner_id = author(request)
    show_new_page(request)

    def build() -> dict[str, Any]:
        people = move_plan.senders(db, request, get_current_owner_id(request))
        address, source = reply_drafts.own_address(db, owner_id)
        return {
            "address": address,
            "known": source != "none" and bool(address.get("street")),
            "saved": bool(move_plan.old_address(db, owner_id)),
            "old": move_plan.old_address(db, owner_id),
            "waiting": [one for one in people if not one["status"]],
            "told": [one for one in people if one["status"]],
        }

    return _page(request, db, "move_address.html", build)


@router.get("/tax/first", include_in_schema=False)
@require_login
def first_tax_home(request: Request) -> RedirectResponse:
    """Open the help for the last year."""
    return RedirectResponse(f"/tax/first/{dt.date.today().year - 1}", status_code=302)


@router.get("/tax/first/{year}", include_in_schema=False)
@require_login
def first_tax_page(request: Request, year: int, db: Session = Depends(get_db)) -> Response:
    """Help with the first tax return: papers, days, work expenses and the way to hand it in."""
    today = dt.date.today()
    if not today.year - 4 <= year < today.year:
        raise HTTPException(status_code=404, detail="Year not found")
    owner_id = author(request)
    show_new_page(request)

    def build() -> dict[str, Any]:
        return {
            "year": year,
            "years": [one for one in range(today.year - 1, today.year - 5, -1)],
            "papers": first_tax.papers(db, request, get_current_owner_id(request), year),
            "required": first_tax.deadline(year, first_tax.REQUIRED),
            "voluntary": first_tax.deadline(year, first_tax.VOLUNTARY),
            "reminder": first_tax.reminder(db, owner_id, year),
            "rates": first_tax.RATES.get(year),
            "today": today,
        }

    return _page(request, db, "first_tax.html", build, f"/tax/{year}")
