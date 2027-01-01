"""One tip at a time (#2142): a feature is introduced in the week in which it helps, not on the first day.

Each tip has a cause in the person's own letters, contracts and dates. A tip appears on an otherwise quiet start page,
at the earliest some days after the last one, and never again once it was used or put away.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models import Contract, FileRecord, MatterDocument, OwnDate
from app.services import guide_state, move_plan, own_dates
from app.services.matters import LINKED, visible_matters
from app.utils.calendar_feed import feed_enabled
from app.utils.features import feature_enabled
from app.utils.start_page import own_files
from app.utils.tax_folder import visible_rows

PART = "tips"
#: Days between the end of one tip and the next.
PAUSE_DAYS = 3
#: A tip nobody reacts to makes room after this many days.
SHOWN_DAYS = 14
#: Whoever has this many letters knows the way around.
MAX_LETTERS = 500


@dataclass(frozen=True)
class Look:
    """What the causes look at."""

    db: Session
    request: Request
    owner_id: str | None
    today: dt.date

    @property
    def account(self) -> str:
        """Return the name guided pages keep the person under."""
        return own_dates.account(self.owner_id)

    def contracts(self, *status: str):
        """Return the person's contracts with one of these states."""
        owned = Contract.owner_id.is_(None) if self.owner_id is None else Contract.owner_id == self.owner_id
        return self.db.query(Contract.id).filter(owned, Contract.status.in_(status))


def _lease_came(look: Look) -> bool:
    if move_plan.moving_day(look.db, look.account) is not None:
        return False
    since = dt.datetime.combine(look.today - dt.timedelta(days=60), dt.time())
    title = or_(FileRecord.document_title.icontains("mietvertrag"), FileRecord.document_title.icontains("lease"))
    letters = own_files(look.db.query(FileRecord.id), look.request, look.owner_id)
    return letters.filter(title, FileRecord.created_at >= since, FileRecord.deleted_at.is_(None)).first() is not None


def _just_moved(look: Look) -> bool:
    day = move_plan.moving_day(look.db, look.account)
    if day is None or not dt.timedelta(0) <= look.today - day <= dt.timedelta(days=60):
        return False
    return not guide_state.load(look.db, look.account, move_plan.PART).get("told")


def _may_cancel_soon(look: Look) -> bool:
    until = look.today + dt.timedelta(days=90)
    dated = look.contracts("active").filter(Contract.cancel_by >= look.today, Contract.cancel_by <= until)
    return dated.filter(Contract.cancelled_on.is_(None)).first() is not None


def _has_contracts(look: Look) -> bool:
    return look.contracts("active", "suggested").first() is not None


def _has_dates(look: Look) -> bool:
    if feed_enabled(look.db, look.account):
        return False
    own = look.db.query(func.count(OwnDate.id)).filter(OwnDate.owner_id == look.account, OwnDate.status == "open")
    if (count := int(own.scalar() or 0)) >= 3:
        return True
    from app.utils.upcoming import tasks_of

    return count + len([1 for _, some in tasks_of(look.db, look.request, look.owner_id) if some[0].due]) >= 3


def _has_matter(look: Look) -> bool:
    several = (
        look.db.query(MatterDocument.matter_id)
        .filter(MatterDocument.status == LINKED)
        .group_by(MatterDocument.matter_id)
        .having(func.count(MatterDocument.id) >= 2)
    )
    from app.models import Matter

    mine = Matter.owner_id.is_(None) if look.owner_id is None else Matter.owner_id == look.owner_id
    return visible_matters(look.db, look.request).filter(mine, Matter.id.in_(several)).first() is not None


def _wage_statement_came(look: Look) -> bool:
    if look.today.month > 7:
        return False
    rows = visible_rows(look.db, look.owner_id, look.request, years=(look.today.year - 1,))
    return any(item.category == "wage_statement" and item.status != "rejected" for item, _ in rows)


@dataclass(frozen=True)
class Tip:
    """A feature with the page it leads to and its cause. ``always``: not part of "tax and deadlines"."""

    key: str
    path: str
    cause: Callable[[Look], bool]
    always: bool = False


#: The one that cannot wait comes first.
TIPS = (
    Tip("move", "/move", _lease_came),
    Tip("address", "/move/address", _just_moved),
    Tip("cancel", "/contracts", _may_cancel_soon),
    Tip("contracts", "/contracts", _has_contracts),
    Tip("calendar", "/account/calendar", _has_dates),
    Tip("first_tax", "/tax/first", _wage_statement_came),
    Tip("matters", "/matters", _has_matter, always=True),
)
KEYS = tuple(tip.key for tip in TIPS)


def _day(value: object) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value or ""))
    except ValueError:
        return None


def current(db: Session, request: Request, owner_id: str | None, today: dt.date | None = None) -> dict[str, str] | None:
    """Return the tip for today as ``key`` and ``path``, or ``None``. A new one is noted and committed."""
    look = Look(db, request, owner_id, today or dt.date.today())
    state = guide_state.load(db, look.account, PART)
    if state.get("off"):
        return None
    closed = set(state.get("closed") or [])
    shown, since = state.get("shown"), _day(state.get("since"))
    offered = [tip for tip in TIPS if tip.key not in closed and (tip.always or feature_enabled("tax_and_deadlines"))]
    if shown and since and (look.today - since).days >= SHOWN_DAYS:
        close(db, look.account, str(shown), look.today)
        db.commit()
        return None
    if shown:
        offered = [tip for tip in offered if tip.key == shown and tip.cause(look)]
        return {"key": offered[0].key, "path": offered[0].path} if offered else None
    last = _day(state.get("last"))
    if not offered or (last and (look.today - last).days < PAUSE_DAYS):
        return None
    letters = own_files(db.query(FileRecord.id), request, owner_id).limit(MAX_LETTERS + 1).count()
    if letters > MAX_LETTERS:
        return None
    tip = next((tip for tip in offered if tip.cause(look)), None)
    if tip is None:
        return None
    guide_state.save(db, look.account, PART, {**state, "shown": tip.key, "since": look.today.isoformat()})
    db.commit()
    return {"key": tip.key, "path": tip.path}


def close(db: Session, owner_id: str, key: str, today: dt.date | None = None) -> None:
    """Never show a tip again: it was used or put away. The caller commits."""
    state = guide_state.load(db, owner_id, PART)
    closed = sorted({*(state.get("closed") or []), key})
    state = {name: value for name, value in state.items() if name not in ("shown", "since")}
    state.update(closed=closed, last=(today or dt.date.today()).isoformat())
    guide_state.save(db, owner_id, PART, state)


def switch(db: Session, owner_id: str, on: bool) -> None:
    """Turn all tips off or on again. The caller commits."""
    state = guide_state.load(db, owner_id, PART)
    state["off"] = not on
    guide_state.save(db, owner_id, PART, state)


def are_on(db: Session, owner_id: str) -> bool:
    """Return whether the person gets tips."""
    return not guide_state.load(db, owner_id, PART).get("off")
