"""Financial accounts of the signed-in user (#1629): list, edit, add by hand and detect from filed statements.

Only the caller's own accounts and own documents. Numbers are returned masked (last four characters only).
"""

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FinancialAccount, FinancialAccountDocument
from app.services.bank_lines import statements_to_read
from app.services.missing_documents import missing_statement_months
from app.tasks.bank_statements import read_bank_statement
from app.utils.encryption import encrypt_value
from app.utils.financial_accounts import (
    apply_proposals,
    candidate_files,
    detect,
    mask,
    number_key,
    web_address,
)
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/financial-accounts", tags=["financial-accounts"])
DbSession = Annotated[Session, Depends(get_db)]

Kind = Literal["current", "savings", "credit_card", "depot", "loan", "payment_service"]
Rhythm = Literal["monthly", "quarterly", "yearly", "none"]
Purpose = Literal["private", "business", "rental"]


class AccountBody(BaseModel):
    """Fields of an account; on update a field left out keeps its value."""

    institution: str | None = Field(default=None, max_length=200)
    kind: Kind | None = None
    label: str | None = Field(default=None, max_length=200)
    number: str | None = Field(default=None, max_length=64, description="IBAN or account number; stored encrypted")
    rhythm: Rhythm | None = None
    purpose: Purpose | None = None
    property_name: str | None = Field(default=None, max_length=120)
    statement_url: str | None = Field(default=None, max_length=500, description="Page to download statements (https)")
    statement_hint: str | None = Field(default=None, max_length=500, description="What to click there")
    status: Literal["suggested", "confirmed", "ignored"] | None = None


class DetectBody(BaseModel):
    """Look for accounts in the statements filed in the last *days* days."""

    days: int = Field(default=90, ge=1, le=3650)
    apply: bool = Field(default=False, description="False only lists the proposals; True stores them as suggested")


def signed_in_owner(request: Request) -> str:
    """Return the caller's owner id or refuse with 401."""
    owner = get_current_owner_id(request)
    if not owner:
        raise HTTPException(status_code=401, detail="Not signed in")
    return owner


def owned_account(db: Session, owner: str, account_id: int) -> FinancialAccount:
    """Return the caller's own account or refuse with 404."""
    account = (
        db.query(FinancialAccount).filter(FinancialAccount.id == account_id, FinancialAccount.owner_id == owner).first()
    )
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found")
    return account


def account_view(db: Session, account: FinancialAccount) -> dict[str, Any]:
    """Return an account as the API shows it, with a masked number."""
    links = (
        db.query(FinancialAccountDocument)
        .filter(FinancialAccountDocument.account_id == account.id)
        .order_by(FinancialAccountDocument.statement_month)
        .all()
    )
    months = sorted({link.statement_month for link in links if link.statement_month})
    return {
        "id": account.id,
        "institution": account.institution,
        "kind": account.kind,
        "label": account.label,
        "number_masked": mask(account.number_last4),
        "rhythm": account.rhythm,
        "purpose": account.purpose,
        "property_name": account.property_name,
        "status": account.status,
        "statement_url": account.statement_url,
        "statement_hint": account.statement_hint,
        "csv_mapping": bool(account.csv_mapping),
        "documents": [{"file_id": link.file_id, "month": link.statement_month} for link in links],
        "months": months,
        "missing_months": list(missing_statement_months(db, account)),
    }


def _apply(db: Session, owner: str, account: FinancialAccount, data: dict[str, Any]) -> None:
    if "number" in data:
        number = data.pop("number")
        if number:
            try:
                key, last4, value = number_key(number)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
            clash = (
                db.query(FinancialAccount.id)
                .filter(
                    FinancialAccount.owner_id == owner,
                    FinancialAccount.number_hash == key,
                    FinancialAccount.id != account.id,
                )
                .first()
            )
            if clash:
                raise HTTPException(status_code=409, detail="You already have an account with this number")
            account.number_hash, account.number_last4, account.number_encrypted = key, last4, encrypt_value(value)
        else:
            account.number_hash = account.number_last4 = account.number_encrypted = None
    if "statement_url" in data:
        try:
            data["statement_url"] = web_address(data["statement_url"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    if "statement_hint" in data:
        data["statement_hint"] = (data["statement_hint"] or "").strip() or None
    for key, value in data.items():
        if key in ("kind", "rhythm", "purpose", "status") and value is None:
            continue
        setattr(account, key, value.strip() if isinstance(value, str) else value)
    if account.purpose != "rental":
        account.property_name = None


@router.get("")
@require_login
def list_accounts(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the caller's accounts: suggested first, then confirmed, then ignored."""
    owner = signed_in_owner(request)
    order = {"suggested": 0, "confirmed": 1, "ignored": 2}
    rows = db.query(FinancialAccount).filter(FinancialAccount.owner_id == owner).all()
    rows.sort(key=lambda a: (order.get(a.status, 3), (a.institution or "").lower(), a.id))
    return {"accounts": [account_view(db, a) for a in rows]}


@router.post("", status_code=201)
@require_login
def add_account(request: Request, body: AccountBody, db: DbSession) -> dict[str, Any]:
    """Add an account by hand; it is confirmed at once."""
    owner = signed_in_owner(request)
    account = FinancialAccount(owner_id=owner, status="confirmed")
    data = body.model_dump(exclude_unset=True)
    data.setdefault("status", "confirmed")
    _apply(db, owner, account, data)
    db.add(account)
    db.commit()
    return account_view(db, account)


@router.patch("/{account_id}")
@require_login
def update_account(request: Request, account_id: int, body: AccountBody, db: DbSession) -> dict[str, Any]:
    """Confirm, ignore or correct an account. Confirming reads its filed statements by rule, without AI."""
    owner = signed_in_owner(request)
    account = owned_account(db, owner, account_id)
    was_confirmed = account.status == "confirmed"
    _apply(db, owner, account, body.model_dump(exclude_unset=True))
    db.commit()
    if account.status == "confirmed" and not was_confirmed:
        for file_id in statements_to_read(db, account):
            read_bank_statement.delay(file_id)
    return account_view(db, account)


def _unread_statements(db: Session, owner: str) -> set[int]:
    accounts = db.query(FinancialAccount).filter(
        FinancialAccount.owner_id == owner, FinancialAccount.status == "confirmed"
    )
    return {file_id for account in accounts for file_id in statements_to_read(db, account)}


@router.post("/detect")
@require_login
def detect_accounts(request: Request, body: DetectBody, db: DbSession) -> dict[str, Any]:
    """Dry run (default) or store the accounts found in the caller's own statements of the last *days* days."""
    owner = signed_in_owner(request)
    proposals = detect(candidate_files(db, owner, body.days))
    result: dict[str, Any] = {"dry_run": not body.apply, "proposals": [p.as_dict() for p in proposals]}
    if body.apply:
        before = _unread_statements(db, owner)
        result.update(apply_proposals(db, owner, proposals))
        for file_id in _unread_statements(db, owner) - before:
            read_bank_statement.delay(file_id)
    return result
