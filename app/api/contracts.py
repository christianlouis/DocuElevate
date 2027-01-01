"""Contracts and fixed costs (#1531): one row per contract, monthly total and next cancel-by dates.

Every endpoint works on the caller's own contracts only.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import Contract, ContractDocument, ContractPrice, ContractReview, FileRecord
from app.services import contract_dates, contract_people, contract_reviews, move_plan, own_dates
from app.tasks.contract_reviews import review_contracts
from app.utils.contract_review import CATEGORIES
from app.utils.contract_terms import MAX_NOTICE, MAX_TERM_MONTHS, UNITS, Terms, compute
from app.utils.contracts import (
    MERGED,
    OPEN_STATUSES,
    PERIOD_MONTHS,
    STATUSES,
    contract_to_dict,
    ensure_cancel_fact,
    merge_contracts,
    next_cancel_dates,
    provider_key,
    reference_key,
    same_contract,
    unmerge_contract,
)
from app.utils.payment_kind import KINDS
from app.utils.protection import LEVEL_E
from app.utils.token_scopes import is_limited_token
from app.utils.upcoming import invalidate_upcoming_counts
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)

router = APIRouter(tags=["contracts"])

MAX_CONTRACTS = 2000

DbSession = Annotated[Session, Depends(get_db)]


class TermsBody(BaseModel):
    """When a contract can be left. Without ``renewal_months`` it runs on without a limit after the term."""

    model_config = ConfigDict(extra="forbid")

    start_date: dt.date | None = None
    term_months: int | None = Field(default=None, ge=0, le=MAX_TERM_MONTHS)
    notice_count: int | None = Field(default=None, ge=0, le=MAX_NOTICE)
    notice_unit: Literal["day", "week", "month"] | None = None
    renewal_months: int | None = Field(default=None, ge=1, le=120)

    @model_validator(mode="after")
    def _whole_notice(self) -> TermsBody:
        if self.notice_count is not None and self.notice_unit not in UNITS:
            raise ValueError("A notice period needs its unit")
        return self


class ContractBody(TermsBody):
    """Fields a person may set on a contract. Unknown fields are rejected."""

    provider: str | None = Field(default=None, min_length=1, max_length=200)
    name: str | None = Field(default=None, max_length=120)
    category: str | None = None
    #: One of the caller's properties, or null for none.
    project_id: int | None = None
    #: One of ``persons`` in the list, or null to go by the holder in the letters.
    person_key: str | None = Field(default=None, max_length=255)
    kind: str | None = Field(default=None, max_length=40)
    reference: str | None = Field(default=None, max_length=200)
    price_cents: int | None = Field(default=None, ge=0, le=10**10)
    currency: str | None = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    period: str | None = None
    payment_kind: str | None = None
    renews_on: dt.date | None = None
    cancel_by: dt.date | None = None
    withdraw_until: dt.date | None = None
    cancelled_on: dt.date | None = None
    ended_on: dt.date | None = None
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
    contract = _own(db, request).filter(Contract.id == contract_id, Contract.status != MERGED).first()
    if contract is None:
        raise HTTPException(status_code=404, detail="Contract not found")
    return contract


def _review_state(review: ContractReview | None) -> dict[str, Any] | None:
    if review is None:
        return None
    running = contract_reviews.is_running(review)
    return {
        # A run that made no progress for a long time was lost.
        "state": "failed" if review.state == contract_reviews.RUNNING_NOW and not running else review.state,
        "calls": review.calls,
        "calls_done": review.calls_done,
        "calls_failed": review.calls_failed,
        "at": review.updated_at.isoformat() if review.updated_at else None,
    }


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
        shown = [c for c in contracts if c.status != MERGED]
    else:
        raise HTTPException(status_code=422, detail="Unknown status")
    twins = same_contract(contracts)
    owner_id = get_current_owner_id(request)
    people = contract_people.people_for(db, owner_id)
    rows = []
    for contract in shown:
        twin = twins.get(contract.id)
        # Only a hint: nothing is merged or dismissed without a click (#1903).
        same_as = (
            {"id": twin.id, "name": twin.name, "provider": twin.provider, "reference": twin.reference} if twin else None
        )
        keys = contract_people.person_of(contract, people)
        rows.append(
            {
                **contract_to_dict(db, contract),
                "same_as": same_as,
                "person": contract_people.group_key(keys),
                "person_key": contract.person_key,
                "income": keys == (contract_people.INCOME,),
            }
        )
    return {
        "contracts": rows,
        "properties": [{"id": p.id, "name": p.name} for p in contract_reviews.properties_of(db, owner_id)],
        "can_review": contract_reviews.available(db, owner_id),
        "review": _review_state(contract_reviews.latest(db, owner_id)),
        "persons": [{"key": one.key, "name": one.name} for one in people.everybody],
        "by_person": contract_people.groups_of([c for c in contracts if c.status != MERGED], people),
        "monthly_total_cents": contract_people.monthly_costs(contracts, people),
        "next_cancel": [
            {"id": c.id, "provider": c.provider, "cancel_by": c.cancel_by.isoformat() if c.cancel_by else None}
            for c in next_cancel_dates(contracts, dt.date.today())
        ],
    }


@router.post("/contracts/review", status_code=202)
@require_login
def look_for_contracts(request: Request, db: DbSession) -> dict[str, Any]:
    """Let the AI look for contracts in all of the caller's letters. ``409`` while it does so already."""
    owner_id = get_current_owner_id(request)
    if not contract_reviews.available(db, owner_id):
        raise HTTPException(status_code=403, detail="The search for contracts is switched off")
    review = contract_reviews.start(db, owner_id)
    if review is None:
        raise HTTPException(status_code=409, detail="The search for contracts is running")
    try:
        review_contracts.delay(int(review.id))
    except Exception as exc:
        logger.warning("Could not queue contract review %s (%s)", review.id, type(exc).__name__)
        review.state = contract_reviews.FAILED
        db.commit()
        raise HTTPException(status_code=503, detail="The search for contracts could not be started") from exc
    return {"review": _review_state(review)}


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
            contract.decided_at = dt.datetime.now(dt.timezone.utc)
            dismissed += 1
    db.commit()
    return {"dismissed": dismissed}


_TERMS = frozenset(TermsBody.model_fields)


def _check(db: Session, owner_id: str | None, data: dict[str, Any]) -> None:
    """Refuse values that are not on the lists, and properties and people of somebody else."""
    if "status" in data and data["status"] not in STATUSES:
        raise HTTPException(status_code=422, detail="Unknown status")
    if data.get("period") is not None and data["period"] not in PERIOD_MONTHS:
        raise HTTPException(status_code=422, detail="Unknown period")
    if data.get("payment_kind") is not None and data["payment_kind"] not in KINDS:
        raise HTTPException(status_code=422, detail="Unknown payment kind")
    if data.get("category") is not None and data["category"] not in CATEGORIES:
        raise HTTPException(status_code=422, detail="Unknown category")
    if data.get("project_id") is not None:
        if data["project_id"] not in {p.id for p in contract_reviews.properties_of(db, owner_id)}:
            raise HTTPException(status_code=422, detail="Unknown property")
    if data.get("person_key") is not None:
        people = contract_people.people_for(db, owner_id)
        if data["person_key"] not in {one.key for one in people.everybody}:
            raise HTTPException(status_code=422, detail="Unknown person")


@router.post("/contracts/terms")
@require_login
def compute_terms(request: Request, body: TermsBody) -> dict[str, Any]:
    """Compute until when a contract with these terms has to be cancelled. Nothing is stored."""
    try:
        result = compute(Terms(**body.model_dump()), dt.date.today())
    except (ValueError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail="Dates out of range") from exc
    if result is None:
        return {"known": False}
    return {
        "known": True,
        "any_time": result.any_time,
        "cancel_by": result.cancel_by.isoformat() if result.cancel_by else None,
        "ends_on": result.ends_on.isoformat() if result.ends_on else None,
    }


@router.post("/contracts", status_code=201)
@require_login
def add_contract(request: Request, body: ContractBody, db: DbSession) -> dict[str, Any]:
    """Add a contract by hand, for example one that was made online and never came as a letter."""
    if is_limited_token(request):
        raise HTTPException(status_code=403, detail="Adding a contract needs a full sign-in")
    data = body.model_dump(exclude_unset=True)
    provider = str(data.get("provider") or "").strip()
    key = provider_key(provider)
    if not key:
        raise HTTPException(status_code=422, detail="A contract needs a provider")
    owner_id = get_current_owner_id(request)
    if _own(db, request).count() >= MAX_CONTRACTS:
        raise HTTPException(status_code=409, detail="Too many contracts")
    _check(db, owner_id, data)
    if data.get("price_cents") is not None:
        data["currency"] = str(data.get("currency") or "EUR").upper()
    data.update(provider=provider, status="active", source="user")
    contract = Contract(owner_id=owner_id, provider_key=key[:200], decided_at=dt.datetime.now(dt.timezone.utc), **data)
    if data.get("reference"):
        contract.reference_key = reference_key(data["reference"])
    db.add(contract)
    db.flush()
    contract_dates.sync(db, contract)
    move_plan.contract_added(db, own_dates.account(owner_id), contract.category)
    db.commit()
    return contract_to_dict(db, contract)


@router.patch("/contracts/{contract_id}")
@require_login
def update_contract(request: Request, contract_id: int, body: ContractBody, db: DbSession) -> dict[str, Any]:
    """Confirm, edit or end a contract. A changed price keeps the old one in the history."""
    contract = _get(db, request, contract_id)
    data = body.model_dump(exclude_unset=True)
    _check(db, contract.owner_id, data)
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
    if "cancel_by" in data and not _TERMS & set(data):
        # The day comes from the person now, not from terms that say something else.
        data.update(notice_count=None, notice_unit=None)
    for key, value in data.items():
        setattr(contract, key, value)
    if "status" in data:
        # Put back on the list as a suggestion means: not decided.
        contract.decided_at = None if data["status"] == "suggested" else dt.datetime.now(dt.timezone.utc)
    if data.get("project_id") is None and "project_id" in data:
        contract.source = "user"  # otherwise the next look at the letters would fill it again
    if set(data) - {"status", "payment_kind", "project_id", "person_key", "cancelled_on", "ended_on"}:
        contract.source = "user"
    ensure_cancel_fact(db, contract)
    contract_dates.sync(db, contract)
    db.commit()
    invalidate_upcoming_counts(contract.owner_id)
    return contract_to_dict(db, contract)


@router.post("/contracts/{contract_id}/merge")
@require_login
def merge_contract(request: Request, contract_id: int, body: MergeBody, db: DbSession) -> dict[str, Any]:
    """Merge another of the caller's contracts into this one, for example after a new contract number.

    The other one stays stored and hidden, so that ``/unmerge`` can take it back.
    """
    keep = _get(db, request, contract_id)
    other = _get(db, request, body.other_id)
    if keep.id == other.id:
        raise HTTPException(status_code=422, detail="A contract cannot be merged with itself")
    merge_contracts(db, keep, other)
    contract_dates.sync(db, keep)
    contract_dates.sync(db, other)
    db.commit()
    return contract_to_dict(db, keep)


@router.post("/contracts/{contract_id}/unmerge")
@require_login
def unmerge(request: Request, contract_id: int, db: DbSession) -> dict[str, Any]:
    """Take a merge back. *contract_id* is the contract that went into another one."""
    contract = _own(db, request).filter(Contract.id == contract_id, Contract.status == MERGED).first()
    if contract is None:
        raise HTTPException(status_code=404, detail="Contract not found")
    keep = db.get(Contract, contract.merged_into_id) if contract.merged_into_id else None
    unmerge_contract(db, contract)
    for one in filter(None, (contract, keep)):
        contract_dates.sync(db, one)
    db.commit()
    return contract_to_dict(db, contract)
