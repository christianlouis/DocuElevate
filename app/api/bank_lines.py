"""Booked lines of an account (#1632): list a month, import a bank export, read the filed statement PDFs.

Lines belong to the account's owner alone.  No other person sees them, also not in the same Tribe, and they are never
sent to a destination.  The uploaded export itself is not kept.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.financial_accounts import account_view, owned_account, signed_in_owner
from app.auth import require_login
from app.database import get_db
from app.models import BankLine, FileRecord, FinancialAccountDocument
from app.services import bank_lines
from app.tasks.bank_statements import read_bank_statement, read_bank_statement_with_ai
from app.tasks.payment_matching import match_payments
from app.utils import bank_import
from app.utils.ai_consent import ai_enabled_for_file
from app.utils.financial_accounts import number_key
from app.utils.protection import LEVEL_E

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/financial-accounts", tags=["financial-accounts"])
DbSession = Annotated[Session, Depends(get_db)]

#: Statements queued by one click; the button can be used again for the rest.
MAX_STATEMENTS = 120
SAMPLE_LINES = 5


@router.get("/{account_id}/lines")
@require_login
def list_lines(
    request: Request,
    account_id: int,
    db: DbSession,
    month: Annotated[str | None, Query(pattern=r"^(19|20|21)\d\d-(0[1-9]|1[0-2])$")] = None,
) -> dict[str, Any]:
    """Return the account, the months that have lines, the lines of one month (default: the newest) and ``unread``.

    ``unread`` are the filed statements without transactions, with ``ai`` (may AI read it) and ``state`` (#1804).
    """
    account = owned_account(db, signed_in_owner(request), account_id)
    months = bank_lines.months_with_lines(db, account)
    chosen = month or (months[0] if months else None)
    return {
        "account": account_view(db, account),
        "months": months,
        "month": chosen,
        "lines": bank_lines.lines_of_month(db, account, chosen) if chosen else [],
        "unread": bank_lines.unread_statements(db, account),
    }


def _mapping(account: Any, typed: str | None) -> tuple[dict[str, Any] | None, bool]:
    """Return the column mapping to use and whether the person just gave it."""
    try:
        if typed:
            return bank_import.check_mapping(json.loads(typed)), True
        return (json.loads(account.csv_mapping) if account.csv_mapping else None), False
    except json.JSONDecodeError:
        raise bank_import.ImportProblem("mapping_incomplete") from None


def _import(db: Session, account: Any, content: bytes, typed: str | None, apply: bool) -> dict[str, Any]:
    mapping, new_mapping = _mapping(account, typed)
    found = bank_import.read_file(content, mapping)
    if found.columns:
        return {"status": "needs_mapping", "columns": found.columns, "sample": found.sample}
    others = {number_key(iban)[0] for iban in found.own_ibans if _valid(iban)} - {account.number_hash}
    if found.own_ibans and others and account.number_hash and account.kind != "credit_card":
        raise bank_import.ImportProblem("other_account")
    days = sorted(line.booking_date for line in found.lines)
    result: dict[str, Any] = {
        "status": "preview",
        "format": found.format_name,
        "lines": len(found.lines),
        "unreadable": found.unreadable,
        "pending": found.pending,
        "first": days[0].isoformat(),
        "last": days[-1].isoformat(),
        "sample": [
            {
                "booking_date": line.booking_date.isoformat(),
                "amount_cents": line.amount_cents,
                "currency": line.currency,
                "counterparty": line.counterparty,
                "reference": line.reference,
            }
            for line in found.lines[:SAMPLE_LINES]
        ],
    }
    if not apply:
        result["new"] = bank_lines.count_new(db, account, found.lines, found.source)
        return result
    result["new"] = bank_lines.store_lines(db, account, found.lines, found.source)
    if new_mapping:
        account.csv_mapping = json.dumps(mapping, ensure_ascii=False)
    db.commit()
    if result["new"]:
        match_payments.delay(str(account.owner_id))
    result["status"] = "imported"
    return result


def _valid(iban: str) -> bool:
    try:
        number_key(iban)
    except ValueError:
        return False
    return True


@router.post("/{account_id}/import")
@require_login
async def import_file(
    request: Request,
    account_id: int,
    db: DbSession,
    file: Annotated[UploadFile, File(description="CSV, CAMT.053 or MT940 export of the bank, up to 5 MB")],
    mapping: Annotated[str | None, Form(max_length=4000, description="JSON: which CSV column means what")] = None,
    apply: Annotated[bool, Form(description="False only shows what would be imported")] = False,
) -> dict[str, Any]:
    """Read a bank export and, with ``apply``, add its new lines. Importing a file twice adds nothing.

    For an unknown CSV the answer is ``needs_mapping`` with the columns; send the same file again with ``mapping``.
    The mapping is kept with the account when the import is applied.
    """
    account = owned_account(db, signed_in_owner(request), account_id)
    content = await file.read(bank_import.MAX_BYTES + 1)
    try:
        return await run_in_threadpool(_import, db, account, content, mapping, apply)
    except bank_import.ImportProblem as problem:
        raise HTTPException(status_code=422, detail=problem.code) from None


@router.delete("/{account_id}/csv-mapping", status_code=204)
@require_login
def forget_mapping(request: Request, account_id: int, db: DbSession) -> None:
    """Forget the column mapping, so that the next unknown CSV asks again."""
    owned_account(db, signed_in_owner(request), account_id).csv_mapping = None
    db.commit()


@router.post("/{account_id}/read-statements", status_code=202)
@require_login
def read_statements(request: Request, account_id: int, db: DbSession) -> dict[str, int]:
    """Queue the account's filed statement PDFs that no line comes from yet; read by rule, without AI."""
    account = owned_account(db, signed_in_owner(request), account_id)
    if account.status != "confirmed":
        raise HTTPException(status_code=409, detail="Confirm the account first")
    done = db.query(BankLine.file_id).filter(BankLine.owner_id == account.owner_id, BankLine.file_id.isnot(None))
    ids = [
        file_id
        for (file_id,) in db.query(FinancialAccountDocument.file_id)
        .filter(
            FinancialAccountDocument.account_id == account.id,
            FinancialAccountDocument.owner_id == account.owner_id,
            FinancialAccountDocument.file_id.notin_(done),
        )
        .order_by(FinancialAccountDocument.statement_month.desc(), FinancialAccountDocument.id.desc())
        .limit(MAX_STATEMENTS)
    ]
    for file_id in ids:
        read_bank_statement.delay(file_id)
    return {"queued": len(ids)}


@router.post("/{account_id}/statements/{file_id}/read-with-ai", status_code=202)
@require_login
def read_statement_with_ai(request: Request, account_id: int, file_id: int, db: DbSession) -> dict[str, str]:
    """Have one statement without transactions read with AI (#1804). Nothing else ever starts this.

    The fixed rules try once more first. What the AI returns is stored only if the balances prove it. ``409`` names
    why it cannot start: ``not_confirmed``, ``has_lines``, ``protected`` or ``ai_off``.
    """
    account = owned_account(db, signed_in_owner(request), account_id)
    link = (
        db.query(FinancialAccountDocument)
        .filter(
            FinancialAccountDocument.account_id == account.id,
            FinancialAccountDocument.owner_id == account.owner_id,
            FinancialAccountDocument.file_id == file_id,
        )
        .with_for_update()
        .first()
    )
    record = db.query(FileRecord).filter(FileRecord.id == file_id, FileRecord.owner_id == account.owner_id).first()
    if link is None or record is None:
        raise HTTPException(status_code=404, detail="Statement not found")
    problem = None
    if account.status != "confirmed":
        problem = "not_confirmed"
    elif bank_lines.has_lines(db, record):
        problem = "has_lines"
    elif record.protection_level == LEVEL_E:
        problem = "protected"
    elif not ai_enabled_for_file(file_id, db=db) or not bank_lines.ai_is_set_up(db, account):
        problem = "ai_off"
    if problem:
        raise HTTPException(status_code=409, detail=problem)
    if not bank_lines.is_waiting(link):  # a second click does not pay twice
        link.ai_state, link.ai_asked_at = bank_lines.QUEUED, datetime.now(timezone.utc)
        db.commit()
        read_bank_statement_with_ai.delay(file_id)
    return {"status": "queued"}
