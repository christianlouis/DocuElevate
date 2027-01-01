"""Own dates (#2139), the move plan (#2140), the new address (#2141), tips (#2142) and the first tax return (#2143).

Everything here belongs to the caller alone. What another person asks for does not exist for them.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy.orm import Session

from app.api.reply_drafts import author
from app.auth import require_login
from app.database import get_db
from app.models import OwnDate
from app.services import first_tax, move_plan, own_dates, reply_drafts, tips
from app.utils.features import require_feature
from app.utils.upcoming import invalidate_upcoming_counts
from app.utils.user_scope import get_current_owner_id

router = APIRouter(tags=["guides"])
DATES = [Depends(require_feature("tax_and_deadlines"))]

DbSession = Annotated[Session, Depends(get_db)]
Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Status = Literal["open", "done", "dismissed"]


def _near(day: dt.date | None) -> dt.date | None:
    """Refuse days that are typing errors; the steps around them must stay inside the calendar."""
    if day is not None and not 2000 <= day.year <= 2200:
        raise ValueError("Date out of range")
    return day


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DateBody(_Body):
    """A date of one's own."""

    title: Line
    due_date: dt.date

    _day = field_validator("due_date")(_near)


class StatusBody(_Body):
    """What became of a date or a step."""

    status: Status


class MoveBody(_Body):
    """The day of the move."""

    day: dt.date

    _day = field_validator("day")(_near)


class AddressBody(_Body):
    """The address before the move and the one after it."""

    old: str = Field(default="", max_length=300)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    street: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    zip: str = Field(pattern=r"^\d{5}$")
    city: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class SenderBody(_Body):
    """Who knows the new address. Without ``status`` it is open again."""

    key: str = Field(min_length=1, max_length=200)
    status: Literal["done", "skip"] | None = None


class LetterBody(_Body):
    """Whom to write to."""

    key: str = Field(min_length=1, max_length=200)


class ReminderBody(_Body):
    """Which last day to remember, or none."""

    kind: Literal["required", "voluntary"] | None


class SwitchBody(_Body):
    """Whether the person wants tips."""

    on: bool


def _shown(row: OwnDate) -> dict[str, Any]:
    return {"id": row.id, "kind": row.kind, "title": row.title, "due_date": row.due_date, "status": row.status}


def _own_date(db: Session, request: Request, date_id: int) -> OwnDate:
    row = db.query(OwnDate).filter_by(id=date_id, owner_id=author(request)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Date not found")
    return row


def _changed(db: Session, request: Request) -> None:
    db.commit()
    invalidate_upcoming_counts(get_current_owner_id(request))


@router.post("/own-dates", status_code=201, dependencies=DATES)
@require_login
def add_date(request: Request, body: DateBody, db: DbSession) -> dict[str, Any]:
    """Remember a date that is in no letter, for example an appointment at the registration office."""
    owner_id = author(request)
    if db.query(OwnDate).filter_by(owner_id=owner_id).count() >= own_dates.MAX_OWN_DATES:
        raise HTTPException(status_code=409, detail="Too many dates")
    row = OwnDate(owner_id=owner_id, kind=own_dates.OWN, title=body.title, due_date=body.due_date, status="open")
    db.add(row)
    _changed(db, request)
    return _shown(row)


@router.patch("/own-dates/{date_id}", dependencies=DATES)
@require_login
def change_date(request: Request, date_id: int, body: StatusBody, db: DbSession) -> dict[str, Any]:
    """Mark a date as done, as not needed, or as open again."""
    row = _own_date(db, request, date_id)
    own_dates.set_status(row, body.status)
    _changed(db, request)
    return _shown(row)


@router.delete("/own-dates/{date_id}", status_code=204, dependencies=DATES)
@require_login
def delete_date(request: Request, date_id: int, db: DbSession) -> None:
    """Delete a date the person entered. A computed one can only be marked as not needed."""
    row = _own_date(db, request, date_id)
    if row.kind != own_dates.OWN:
        raise HTTPException(status_code=409, detail="This date is computed")
    db.delete(row)
    _changed(db, request)


@router.put("/move", dependencies=DATES)
@require_login
def plan_move(request: Request, body: MoveBody, db: DbSession) -> dict[str, Any]:
    """Make the plan for a move, or move its open steps to another day."""
    owner_id = author(request)
    move_plan.set_day(db, owner_id, body.day)
    _changed(db, request)
    return {"day": body.day, "steps": move_plan.steps_of(db, owner_id)}


@router.delete("/move", status_code=204, dependencies=DATES)
@require_login
def forget_move(request: Request, db: DbSession) -> None:
    """Delete the plan with its steps."""
    move_plan.forget(db, author(request))
    _changed(db, request)


@router.put("/move/address", dependencies=DATES)
@require_login
def keep_address(request: Request, body: AddressBody, db: DbSession) -> dict[str, bool]:
    """Keep both addresses. The new one is the sender of the next letters."""
    owner_id = author(request)
    move_plan.keep_old_address(db, owner_id, body.old)
    address = {"name": body.name, "extra": "", "street": body.street, "zip": body.zip, "city": body.city}
    reply_drafts.keep_sender(db, owner_id, address)
    db.commit()
    return {"saved": True}


@router.patch("/move/senders", dependencies=DATES)
@require_login
def mark_sender(request: Request, body: SenderBody, db: DbSession) -> dict[str, Any]:
    """Note who knows the new address."""
    _sender(db, request, body.key)
    move_plan.mark(db, author(request), body.key, body.status)
    db.commit()
    return {"key": body.key, "status": body.status}


def _sender(db: Session, request: Request, key: str) -> dict[str, Any]:
    author(request)
    found = next(
        (one for one in move_plan.senders(db, request, get_current_owner_id(request)) if one["key"] == key), None
    )
    if found is None:
        raise HTTPException(status_code=404, detail="Sender not found")
    return found


@router.post("/move/letters", status_code=201, dependencies=DATES)
@require_login
def write_letter(request: Request, body: LetterBody, db: DbSession) -> dict[str, int]:
    """Prepare the letter with the new address. Nothing is sent."""
    sender = _sender(db, request, body.key)
    if not sender["name"]:
        raise HTTPException(status_code=409, detail="No name to write to")
    draft = move_plan.write(db, author(request), sender)
    db.commit()
    return {"id": int(draft.id)}


@router.put("/first-tax/{year}", dependencies=DATES)
@require_login
def remember_tax(request: Request, year: int, body: ReminderBody, db: DbSession) -> dict[str, Any]:
    """Put the last day for the tax return of a year under "What is coming up", or take it away."""
    if not 2015 <= year <= dt.date.today().year:
        raise HTTPException(status_code=404, detail="Year not found")
    day = first_tax.remind(db, author(request), year, body.kind)
    _changed(db, request)
    return {"year": year, "due_date": day}


@router.post("/tips/{key}/close", status_code=204)
@require_login
def close_tip(request: Request, key: str, db: DbSession) -> None:
    """Put a tip away for good."""
    if key not in tips.KEYS:
        raise HTTPException(status_code=404, detail="Tip not found")
    tips.close(db, author(request), key)
    db.commit()


@router.put("/tips")
@require_login
def switch_tips(request: Request, body: SwitchBody, db: DbSession) -> dict[str, bool]:
    """Turn all tips off or on."""
    tips.switch(db, author(request), body.on)
    db.commit()
    return {"on": body.on}
