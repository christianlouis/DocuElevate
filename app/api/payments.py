"""Payments and their receipts (#1606): the lists of a year, and yes, no, undo and link by hand.

Everything here is limited to the caller's own bank lines and own documents; nobody else, also not in the same Tribe,
sees or changes them.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.financial_accounts import signed_in_owner
from app.auth import require_login
from app.database import get_db
from app.models import BankLine
from app.services import adviser_package
from app.services import payment_matching as pm
from app.tasks.payment_matching import match_payments
from app.tasks.tax_export import build_tax_export
from app.utils.payment_rules import SUM_MAX
from app.utils.tax_folder import create_export

router = APIRouter(prefix="/payments", tags=["payments"])
DbSession = Annotated[Session, Depends(get_db)]


class LinkBody(BaseModel):
    """The documents that belong to a payment."""

    model_config = ConfigDict(extra="forbid")
    file_ids: list[int] = Field(min_length=1, max_length=SUM_MAX)


class LineBody(BaseModel):
    """What the person says about a payment."""

    model_config = ConfigDict(extra="forbid")
    no_receipt_needed: bool


def _line(request: Request, db: Session, line_id: int) -> BankLine:
    line = pm.owned_line(db, signed_in_owner(request), line_id)
    if line is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    return line


@router.post("/match", status_code=202)
@require_login
def start_matching(request: Request) -> dict[str, str]:
    """Look for matching receipts again, by fixed rules and without AI."""
    match_payments.delay(signed_in_owner(request))
    return {"status": "queued"}


@router.get("/{year}")
@require_login
def get_year(
    request: Request,
    year: Annotated[int, Path(ge=1990, le=2100)],
    db: DbSession,
    month: Annotated[int | None, Query(ge=1, le=12)] = None,
) -> dict[str, Any]:
    """Suggestions, payments without a receipt, receipts without a payment and what is matched."""
    return pm.overview(db, signed_in_owner(request), year, f"{year:04d}-{month:02d}" if month else None)


@router.get("/{year}/missing")
@require_login
def get_missing(
    request: Request,
    year: Annotated[int, Path(ge=1990, le=2100)],
    db: DbSession,
    month: Annotated[int | None, Query(ge=1, le=12)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Date, amount and payee of business payments without a receipt; the only list a limited token can read."""
    return pm.missing_receipts(db, signed_in_owner(request), year, month, limit, offset)


@router.post("/{year}/package", status_code=202)
@require_login
def start_package(request: Request, year: Annotated[int, Path(ge=1990, le=2100)], db: DbSession) -> dict[str, Any]:
    """Build the ZIP for the tax adviser (#1618).

    It holds every line of the business accounts, payments from private accounts only when a confirmed business
    receipt belongs to them, the receipts, the statements of the business accounts and the open points.  Status,
    download and link work as for the other exports under ``/api/tax-folder/exports/{id}``.
    """
    owner = signed_in_owner(request)
    if not adviser_package.collect(db, owner, year).payments and not adviser_package.has_receipts(db, owner, year):
        raise HTTPException(status_code=409, detail="nothing_to_export")
    export = create_export(db, owner, year, owner, False, export_format="package")
    build_tax_export.delay(export.id)
    return {"id": export.id, "status": export.status}


@router.get("/lines/{line_id}/candidates")
@require_login
def get_candidates(request: Request, line_id: int, db: DbSession) -> dict[str, Any]:
    """Own documents that could belong to this payment, best first."""
    return {"documents": pm.candidates(db, _line(request, db, line_id))}


@router.post("/lines/{line_id}/links")
@require_login
def link_documents(request: Request, line_id: int, body: LinkBody, db: DbSession) -> dict[str, str]:
    """Link documents with a payment by hand."""
    line = _line(request, db, line_id)
    try:
        pm.link(db, line, body.file_ids)
    except pm.PaymentError as problem:
        raise HTTPException(status_code=404, detail=problem.code) from None
    db.commit()
    return {"status": pm.LINKED}


@router.post("/lines/{line_id}/accept")
@require_login
def accept_suggestion(request: Request, line_id: int, db: DbSession) -> dict[str, int]:
    """Say yes to the suggestion for a payment."""
    changed = pm.accept(db, _line(request, db, line_id))
    db.commit()
    return {"linked": changed}


@router.post("/lines/{line_id}/undo")
@require_login
def undo_links(request: Request, line_id: int, db: DbSession) -> dict[str, int]:
    """Say no to a suggestion or undo a link; the same pair is not proposed again."""
    changed = pm.undo(db, _line(request, db, line_id))
    db.commit()
    return {"removed": changed}


@router.put("/lines/{line_id}")
@require_login
def set_line(request: Request, line_id: int, body: LineBody, db: DbSession) -> dict[str, bool]:
    """Say that a payment needs no receipt, or take that back."""
    line = _line(request, db, line_id)
    line.no_receipt_needed = body.no_receipt_needed
    db.commit()
    return {"no_receipt_needed": body.no_receipt_needed}
