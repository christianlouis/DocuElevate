"""Monthly receipts session (#1620): the month's page data, confirm a group, close and reopen, the reminder."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, FileRecord
from app.tasks.agent_sidecar import queue_sidecar_refresh
from app.utils import receipt_session as rs
from app.utils.receipt_inbox import queue_after_confirm
from app.utils.start_page import own_files
from app.utils.tax_categories import PURPOSES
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
