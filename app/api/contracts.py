"""Contracts and fixed costs (#1531): one row per contract, monthly total and next cancel-by dates.

Every endpoint works on the caller's own contracts only.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import Contract, ContractDocument, ContractPrice, FileRecord
from app.utils.contracts import (
    OPEN_STATUSES,
    PERIOD_MONTHS,
    STATUSES,
    contract_to_dict,
    ensure_cancel_fact,
    merge_contracts,
    monthly_total,
    next_cancel_dates,
    same_contract,
)
from app.utils.payment_kind import KINDS
from app.utils.protection import LEVEL_E
from app.utils.token_scopes import is_limited_token
from app.utils.upcoming import invalidate_upcoming_counts
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)

router = APIRouter(tags=["contracts"])

DbSession = Annotated[Session, Depends(get_db)]


class ContractBody(BaseModel):
    """Fields a person may set on a contract. Unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = Field(default=None, min_length=1, max_length=200)
    kind: str | None = Field(default=None, max_length=40)
    reference: str | None = Field(default=None, max_length=200)
    price_cents: int | None = Field(default=None, ge=0, le=10**10)
    currency: str | None = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    period: str | None = None
    payment_kind: str | None = None
    start_date: dt.date | None = None
    renews_on: dt.date | None = None
    cancel_by: dt.date | None = None
    status: str | None = None


class DismissBody(BaseModel):
    """Suggestions that are no contracts."""

    ids: list[int] = Field(min_length=1, max_length=1000)


class MergeBody(BaseModel):
    """The contract to merge into this one."""

    other_id: int


def _own(db: Session, request: Request):
    owner_id = get_current_owner_id(request)
    query = db.query(Contract)
    query = query.filter(Contract.owner_id.is_(None) if owner_id is None else Contract.owner_id == owner_id)
    if is_limited_token(request):
        # A contract repeats what its documents say; one with a level E document does not exist for agents (#1577).
        locked = (
            db.query(ContractDocument.contract_id)
            .join(FileRecord, FileRecord.id == ContractDocument.file_id)
            .filter(FileRecord.protection_level == LEVEL_E)
        )
        query = query.filter(Contract.id.notin_(locked))
    return query


def _get(db: Session, request: Request, contract_id: int) -> Contract:
    contract = _own(db, request).filter(Contract.id == contract_id).first()
    if contract is None:
        raise HTTPException(status_code=404, detail="Contract not found")
    return contract


@router.get("/contracts")
@require_login
def list_contracts(request: Request, db: DbSession, status: str = "open") -> dict[str, Any]:
    """List the caller's contracts (``open`` = suggested and active), with the monthly total and next dates."""
    contracts = _own(db, request).order_by(Contract.provider, Contract.id).all()
    if status == "open":
        shown = [c for c in contracts if c.status in OPEN_STATUSES]
    elif status in STATUSES:
        shown = [c for c in contracts if c.status == status]
    elif status == "all":
        shown = contracts
    else:
        raise HTTPException(status_code=422, detail="Unknown status")
    twins = same_contract(contracts)
    rows = []
    for contract in shown:
        twin = twins.get(contract.id)
        # Only a hint: nothing is merged or dismissed without a click (#1903).
        same_as = {"id": twin.id, "provider": twin.provider, "reference": twin.reference} if twin else None
        rows.append({**contract_to_dict(db, contract), "same_as": same_as})
    return {
        "contracts": rows,
        "monthly_total_cents": monthly_total(contracts),
        "next_cancel": [
            {"id": c.id, "provider": c.provider, "cancel_by": c.cancel_by.isoformat() if c.cancel_by else None}
            for c in next_cancel_dates(contracts, dt.date.today())
        ],
    }


@router.post("/contracts/dismiss")
@require_login
def dismiss_contracts(request: Request, body: DismissBody, db: DbSession) -> dict[str, int]:
    """Take suggestions that are no contracts off the list. They stay stored and can be put back."""
    ids = set(body.ids)
    contracts = _own(db, request).filter(Contract.id.in_(ids)).all()
    if len(contracts) != len(ids):
        raise HTTPException(status_code=404, detail="Contract not found")
    dismissed = 0
    for contract in contracts:
        if contract.status == "suggested":
            contract.status = "dismissed"
            dismissed += 1
    db.commit()
    return {"dismissed": dismissed}


@router.patch("/contracts/{contract_id}")
@require_login
def update_contract(request: Request, contract_id: int, body: ContractBody, db: DbSession) -> dict[str, Any]:
    """Confirm, edit or end a contract. A changed price keeps the old one in the history."""
    contract = _get(db, request, contract_id)
    data = body.model_dump(exclude_unset=True)
    if "status" in data and data["status"] not in STATUSES:
        raise HTTPException(status_code=422, detail="Unknown status")
    if data.get("period") is not None and data["period"] not in PERIOD_MONTHS:
        raise HTTPException(status_code=422, detail="Unknown period")
    if data.get("payment_kind") is not None and data["payment_kind"] not in KINDS:
        raise HTTPException(status_code=422, detail="Unknown payment kind")
    if "price_cents" in data and contract.price_cents is not None and data["price_cents"] != contract.price_cents:
        db.add(
            ContractPrice(
                contract_id=contract.id,
                price_cents=contract.price_cents,
                currency=contract.currency,
                period=contract.period,
                valid_until=dt.date.today() - dt.timedelta(days=1),
            )
        )
    if data.get("currency"):
        data["currency"] = data["currency"].upper()
    for key, value in data.items():
        setattr(contract, key, value)
    if set(data) - {"status", "payment_kind"}:
        contract.source = "user"
    ensure_cancel_fact(db, contract)
    db.commit()
    invalidate_upcoming_counts(contract.owner_id)
    return contract_to_dict(db, contract)


@router.post("/contracts/{contract_id}/merge")
@require_login
def merge_contract(request: Request, contract_id: int, body: MergeBody, db: DbSession) -> dict[str, Any]:
    """Merge another of the caller's contracts into this one, for example after a new contract number."""
    keep = _get(db, request, contract_id)
    other = _get(db, request, body.other_id)
    if keep.id == other.id:
        raise HTTPException(status_code=422, detail="A contract cannot be merged with itself")
    merge_contracts(db, keep, other)
    db.commit()
    return contract_to_dict(db, keep)
