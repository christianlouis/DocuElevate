"""Dates without a letter (#2139): entered by hand, or computed from a contract, a move or a tax year.

They stand between the dates from letters: on the page "What is coming up", in the calendar, in the number on the start
page and in the reminders.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import OwnDate
from app.utils.fact_reminders import REMINDER_HOUR, instance_now, language_of_owner, notify_owner
from app.utils.i18n import DEFAULT_LANGUAGE, format_date, translate

logger = logging.getLogger(__name__)

OWN, MOVE, CONTRACT, WITHDRAW, TAX = "own", "move", "contract", "withdraw", "tax"
STATUSES = ("open", "done", "dismissed")
#: How many days before the date the one reminder goes out.
LEAD_DAYS = {OWN: 1, MOVE: 3, CONTRACT: 28, WITHDRAW: 4, TAX: 30}
#: Nothing can be done any more once these have passed, so they are never overdue.
_GONE_WHEN_PAST = (CONTRACT, WITHDRAW)
MAX_OWN_DATES = 500


def account(owner_id: str | None) -> str:
    """Return the name the dates of a person are kept under; without sign-in there is one person."""
    return owner_id or "default"


def _rows(db: Session, owner_id: str, status: str, today: dt.date) -> Query:
    query = db.query(OwnDate).filter(OwnDate.owner_id == owner_id, OwnDate.status == status)
    if status == "open":
        query = query.filter(or_(OwnDate.kind.notin_(_GONE_WHEN_PAST), OwnDate.due_date >= today))
    return query


def dates_of(
    db: Session, owner_id: str, status: str = "open", *, until: dt.date | None = None, today: dt.date | None = None
) -> list[OwnDate]:
    """Return the dates of a person, soonest first."""
    query = _rows(db, owner_id, status, today or dt.date.today())
    if until is not None:
        query = query.filter(OwnDate.due_date <= until)
    return query.order_by(OwnDate.due_date, OwnDate.id).limit(MAX_OWN_DATES).all()


def find(db: Session, owner_id: str, ref: str) -> OwnDate | None:
    """Return the computed date that belongs to *ref*."""
    return db.query(OwnDate).filter_by(owner_id=owner_id, ref=ref).one_or_none()


def put(
    db: Session, owner_id: str, kind: str, ref: str, due: dt.date, title: str = "", *, reopen: bool = False
) -> OwnDate:
    """Create or move a computed date. With *reopen* a new day is a new task, also after the old one was done.

    The caller commits and forgets the cached counts.
    """
    row = find(db, owner_id, ref)
    if row is None:
        row = OwnDate(owner_id=owner_id, kind=kind, ref=ref, title=title[:200], due_date=due, status="open")
        db.add(row)
    elif row.due_date != due and reopen:
        row.status, row.resolved_at = "open", None
    row.due_date, row.title = due, title[:200]
    db.flush()
    return row


def drop(db: Session, owner_id: str, ref: str) -> None:
    """Forget a computed date. The caller commits."""
    db.query(OwnDate).filter_by(owner_id=owner_id, ref=ref).delete(synchronize_session="fetch")


def set_status(row: OwnDate, status: str) -> None:
    """Mark a date as done, as not needed, or as open again. The caller commits."""
    row.status = status
    row.resolved_at = None if status == "open" else dt.datetime.now(dt.timezone.utc)


def label_of(row: OwnDate, language: str | None) -> str:
    """Return what the date is called."""
    title = str(row.title or "")
    if row.kind == MOVE:
        return translate(f"move.step.{str(row.ref).split(':', 1)[1]}.title", language)
    if row.kind in (CONTRACT, WITHDRAW, TAX):
        return translate(f"own_dates.{row.kind}", language, name=title)
    return title


def path_of(row: OwnDate) -> str | None:
    """Return the page that helps with the date, or ``None`` for one the person entered."""
    number = str(row.ref or "").rpartition(":")[2]
    if row.kind == MOVE:
        return "/move"
    if row.kind in (CONTRACT, WITHDRAW):
        return f"/contracts/{number}/terms"
    return f"/tax/first/{number}" if row.kind == TAX else None


def item(row: OwnDate, language: str | None, group: str) -> dict[str, Any]:
    """Return a date the way "What is coming up" shows its tasks."""
    label = label_of(row, language)
    return {
        "id": f"own-{row.id}",
        "own": row.id,
        "label": label,
        "kind": row.kind,
        "due_date": row.due_date.isoformat(),
        "amount_cents": None,
        "currency": None,
        "paid_on": None,
        "status": row.status,
        "group": group,
        "path": path_of(row),
        "note": translate(f"own_dates.note_{row.kind}", language),
        "document": None,
        "also_in": [],
        "can_pay": False,
    }


def calendar_lines(db: Session, owner_id: str, base_url: str, stamp: str, today: dt.date) -> list[str]:
    """Return the open dates as entries of the calendar feed."""
    from app.utils.calendar_feed import escape_text

    language = language_of_owner(db, owner_id)
    lines: list[str] = []
    for row in dates_of(db, owner_id, today=today):
        url = f"{base_url}{path_of(row) or '/upcoming'}"
        lines += [
            "BEGIN:VEVENT",
            f"UID:own-{row.id}@docuelevate",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{row.due_date:%Y%m%d}",
            f"DTEND;VALUE=DATE:{row.due_date + dt.timedelta(days=1):%Y%m%d}",
            f"SUMMARY:{escape_text(label_of(row, language))}",
            f"DESCRIPTION:{escape_text(url)}",
            f"URL:{url}",
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    return lines


def send_reminders(db: Session, now: dt.datetime | None = None) -> int:
    """Remind each person once of every date, some days ahead. Safe to repeat. Returns how many dates were named."""
    local = instance_now(now)
    if local.hour < REMINDER_HOUR:
        return 0
    today = local.date()
    near = or_(
        *(
            and_(OwnDate.kind == kind, OwnDate.due_date >= today, OwnDate.due_date <= today + dt.timedelta(days=days))
            for kind, days in LEAD_DAYS.items()
        )
    )
    told = or_(OwnDate.reminded_for.is_(None), OwnDate.reminded_for != OwnDate.due_date)
    rows = db.query(OwnDate).filter(OwnDate.status == "open", near, told).order_by(OwnDate.owner_id, OwnDate.due_date)
    grouped: dict[str, list[OwnDate]] = {}
    for row in rows:
        grouped.setdefault(str(row.owner_id), []).append(row)
    base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    count = 0
    for owner_id, dates in grouped.items():
        language = language_of_owner(db, owner_id)
        detail = [
            f"- {format_date(one.due_date, language or DEFAULT_LANGUAGE)} · {label_of(one, language)}"
            for one in dates[:5]
        ]
        if len(dates) > len(detail):
            detail.append(translate("reminders.more", language, count=len(dates) - len(detail)))
        suffix = "one" if len(dates) == 1 else "many"
        try:
            notify_owner(
                db,
                owner_id,
                title=translate(f"own_dates.remind_{suffix}", language, count=len(dates)),
                detail="\n".join([*detail, translate("reminders.link", language, url=f"{base}/upcoming")]),
                push_key=f"reminders.push_{suffix}",
                count=len(dates),
            )
        except Exception as exc:  # noqa: BLE001 - one person must not stop the others
            logger.warning("Reminder about own dates failed (%s)", type(exc).__name__)
            continue
        for one in dates:
            one.reminded_for = one.due_date
        db.commit()
        count += len(dates)
    return count
