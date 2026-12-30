"""Monthly receipts session (#1620): the month's page data, confirm a group, close and reopen, the reminder."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.financial_accounts import owned_account
from app.auth import require_login
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, FileRecord, TaxItem
from app.tasks.agent_sidecar import queue_sidecar_refresh
from app.tasks.bank_statements import read_bank_statement
from app.utils import receipt_session as rs
from app.utils.financial_accounts import link_statement
from app.utils.i18n import detect_language, translate
from app.utils.receipt_inbox import queue_after_confirm
from app.utils.start_page import own_files
from app.utils.tax_categories import PURPOSES
from app.utils.tax_review import after_answers
from app.utils.user_scope import get_current_owner_id, has_file_role

router = APIRouter(prefix="/receipt-months", tags=["Receipts"])
DbSession = Annotated[Session, Depends(get_db)]
Month = Annotated[str, Path(pattern=r"^(19|20|21)\d\d-(0[1-9]|1[0-2])$")]


class GroupBody(BaseModel):
    """Confirm the suggested entries of one purpose."""

    model_config = ConfigDict(extra="forbid")
    purpose: str = Field(max_length=12)


class ReminderBody(BaseModel):
    """The reminder: off by default; weekday 0 = Monday … 6 = Sunday, week 1-4 or 5 = last."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool
    weekday: int = Field(default=rs.DEFAULT_WEEKDAY, ge=0, le=6)
    week: int = Field(default=rs.DEFAULT_WEEK, ge=1, le=5)


class AccountMonthBody(BaseModel):
    """What the person says about one account in this month; a field left out keeps its value."""

    model_config = ConfigDict(extra="forbid")
    not_needed: bool | None = None
    upload_hash: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", description="SHA-256 of the statement that is uploaded next"
    )


def _me(request: Request) -> str:
    return get_current_owner_id(request) or "default"


def _own(request: Request, db: Session) -> Any:
    return own_files(db.query(FileRecord), request, get_current_owner_id(request))


@router.get("/reminder")
@require_login
def get_reminder(request: Request, db: DbSession) -> dict[str, Any]:
    """The reminder setting and its next date."""
    return rs.reminder_view(rs.reminder_of(db, _me(request)))


@router.put("/reminder")
@require_login
def put_reminder(request: Request, body: ReminderBody, db: DbSession) -> dict[str, Any]:
    """Switch the reminder on or off and choose its day."""
    return rs.reminder_view(rs.save_reminder(db, _me(request), body.enabled, body.weekday, body.week))


@router.get("/{month}")
@require_login
def get_month(request: Request, month: Month, db: DbSession) -> dict[str, Any]:
    """Statements, the month's documents in groups with their suggestions, and the summary."""
    return rs.session(db, _own(request, db), _me(request), month)


@router.get("/{month}/statements")
@require_login
def get_statements(request: Request, month: Month, db: DbSession) -> dict[str, Any]:
    """Only the account checklist of the month, with the instruction as text (browser extension, #1631)."""
    locale = detect_language(request)
    rows = rs.statements(db, _me(request), month)
    for row in rows:
        source = row["source"]
        text = source["hint"] or (
            translate(f"statement_hint.{source['hint_key']}", locale) if source["hint_key"] else ""
        )
        row["source"] = {"url": source["url"], "hint": text}
    return {"month": month, "statements": rows}


@router.put("/{month}/accounts/{account_id}")
@require_login
def set_account_month(
    request: Request, month: Month, account_id: int, body: AccountMonthBody, db: DbSession
) -> dict[str, Any]:
    """Say that no statement is needed, or announce the file that is uploaded for this account and month.

    The announced document is linked as soon as it is processed; if it is there already, at once.
    """
    me = _me(request)
    note = rs.month_note(db, owned_account(db, me, account_id), month)
    if body.not_needed is not None:
        note.not_needed = body.not_needed
    if body.upload_hash:
        note.upload_hash, note.not_needed = body.upload_hash, False
        db.flush()
        record = (
            db.query(FileRecord)
            .filter(
                FileRecord.owner_id == me, FileRecord.filehash == body.upload_hash, FileRecord.is_duplicate.is_(False)
            )
            .first()
        )
        if record is not None and link_statement(db, record) is not None:
            db.commit()
            read_bank_statement.delay(record.id)
    db.commit()
    row = next((r for r in rs.statements(db, me, month) if r["account_id"] == account_id), None)
    return {"state": row["state"] if row else None}


@router.post("/{month}/confirm")
@require_login
def confirm(request: Request, month: Month, body: GroupBody, db: DbSession) -> dict[str, Any]:
    """Confirm every suggested entry of one purpose on the month's documents."""
    if body.purpose not in PURPOSES:
        raise HTTPException(status_code=422, detail="Unknown purpose")
    me = _me(request)
    changed, files = rs.confirm_group(
        db, _own(request, db), month, body.purpose,
        lambda record: has_file_role(record, me, db, minimum_role=FILE_SHARE_ROLE_EDITOR),
    )  # fmt: skip
    for file_id in sorted(files):
        queue_sidecar_refresh(file_id, db)
        queue_after_confirm(db, file_id)  # receipt inbox by mail (#1649)
    after_answers(
        db,
        db.query(TaxItem)
        .filter(TaxItem.file_id.in_(files), TaxItem.status == "confirmed", TaxItem.source == "user")
        .all(),
    )
    return {"confirmed": changed}


@router.post("/{month}/close")
@require_login
def close(request: Request, month: Month, db: DbSession) -> dict[str, Any]:
    """Close the month; ``closed_gaps`` when statements or decisions are still missing."""
    return {"state": rs.close_month(db, _own(request, db), _me(request), month)}


@router.post("/{month}/reopen")
@require_login
def reopen(request: Request, month: Month, db: DbSession) -> dict[str, Any]:
    """Undo closing."""
    return {"state": rs.reopen_month(db, _me(request), month)}
