"""Monthly receipts session (#1620): one page per month that walks through statements, receipts and closing.

The month is the **intake** month of a document, so a late receipt simply lands in the next session and no month
stays open for ever; the tax year on a tax entry still decides the tax.  Everything shown is a suggestion until
the person clicks: the groups come from the tax entries that already exist (#1529, purpose from #1581), and an
entry the person confirmed or changed (source ``user``) is never touched again by the AI.

The reminder is off until switched on.  Its day is a weekday in a week of the month (default: first Saturday);
it is one mail and one entry in the calendar feed, never a push, a score or a streak.
"""

from __future__ import annotations

import calendar
import datetime as dt
import json
import logging
import re
from typing import Any

from sqlalchemy import exists
from sqlalchemy.orm import Query, Session, aliased

from app.models import (
    BankLine,
    FileRecord,
    FinancialAccount,
    FinancialAccountDocument,
    FinancialAccountMonth,
    ReceiptMonth,
    ReceiptReminder,
    TaxItem,
)
from app.services.payment_matching import overview
from app.utils.features import feature_enabled
from app.utils.financial_accounts import statement_source
from app.utils.paperless_fields import document_date
from app.utils.tax_learning import settle
from app.utils.upcoming import _correspondent

logger = logging.getLogger(__name__)

MONTH_RE = re.compile(r"^(19|20|21)\d\d-(0[1-9]|1[0-2])$")
MAX_DOCUMENTS = 500
STATES = ("open", "closed", "closed_gaps")
GROUPS = ("tax", "not_relevant", "unclear")
DEFAULT_WEEKDAY = 5  # Saturday
DEFAULT_WEEK = 1
LAST_WEEK = 5


def valid_month(month: str) -> bool:
    """True for ``YYYY-MM`` between 1900 and 2199."""
    return bool(MONTH_RE.match(month or ""))


def month_bounds(month: str) -> tuple[dt.datetime, dt.datetime]:
    """Start (inclusive) and end (exclusive) of a month in UTC."""
    year, number = int(month[:4]), int(month[5:7])
    start = dt.datetime(year, number, 1, tzinfo=dt.timezone.utc)
    end = dt.datetime(year + (number == 12), number % 12 + 1, 1, tzinfo=dt.timezone.utc)
    return start, end


def previous_month(today: dt.date) -> str:
    """The month before *today*, the one a session at the start of a month is about."""
    first = today.replace(day=1) - dt.timedelta(days=1)
    return f"{first.year:04d}-{first.month:02d}"


def _metadata(record: FileRecord) -> dict[str, Any]:
    try:
        data = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- step 1: statements


def _expected(account: FinancialAccount, filed: list[str], month: str) -> bool:
    """Is a statement of *account* due for *month*? Never before the account was known (first statement or added)."""
    known = list(filed)
    if account.created_at:
        known.append(account.created_at.strftime("%Y-%m"))
    if known and month < min(known):
        return False
    if account.rhythm == "monthly":
        return True
    if account.rhythm == "quarterly":
        first = min(filed) if filed else None
        anchor = int(first[5:7]) if first else 3
        return (int(month[5:7]) - anchor) % 3 == 0
    return False


def _filed_months(db: Session, account: FinancialAccount) -> dict[str, int]:
    """Month → document of the statements filed for *account*.

    One PDF can report on several accounts but is linked to one; for the others its lines show that it is there.
    """
    links = db.query(FinancialAccountDocument.statement_month, FinancialAccountDocument.file_id).filter(
        FinancialAccountDocument.owner_id == account.owner_id, FinancialAccountDocument.statement_month.isnot(None)
    )
    own = links.filter(FinancialAccountDocument.account_id == account.id)
    files = db.query(BankLine.file_id).filter(BankLine.account_id == account.id, BankLine.file_id.isnot(None))
    shared = links.filter(FinancialAccountDocument.file_id.in_(files.distinct()))
    return {str(month): int(file_id) for month, file_id in [*shared.all(), *own.all()]}


def statements(db: Session, owner_id: str, month: str) -> list[dict[str, Any]]:
    """One row per confirmed account of the person that gets a statement for *month*.

    ``state`` is ``filed``, ``uploaded`` (chosen in the checklist, still being processed), ``not_needed`` or
    ``missing``.
    """
    rows = []
    accounts = (
        db.query(FinancialAccount)
        .filter(FinancialAccount.owner_id == owner_id, FinancialAccount.status == "confirmed")
        .order_by(FinancialAccount.institution, FinancialAccount.id)
        .all()
    )
    notes = {
        int(note.account_id): note
        for note in db.query(FinancialAccountMonth)
        .filter(FinancialAccountMonth.owner_id == owner_id, FinancialAccountMonth.month == month)
        .all()
    }
    for account in accounts:
        filed = _filed_months(db, account)
        if not _expected(account, list(filed), month):
            continue
        note = notes.get(int(account.id))
        state = "missing"
        if month in filed:
            state = "filed"
        elif note is not None and note.not_needed:
            state = "not_needed"
        elif note is not None and note.upload_hash:
            state = "uploaded"
        rows.append(
            {
                "account_id": account.id,
                "institution": account.institution or "",
                "label": account.label or "",
                "last4": account.number_last4 or "",
                "kind": account.kind,
                "state": state,
                "present": state == "filed",
                "file_id": filed.get(month),
                "source": statement_source(account),
            }
        )
    return rows


def month_note(db: Session, account: FinancialAccount, month: str) -> FinancialAccountMonth:
    """The stored note about one month of an account; a new one is added to the session."""
    note = (
        db.query(FinancialAccountMonth)
        .filter(FinancialAccountMonth.account_id == account.id, FinancialAccountMonth.month == month)
        .first()
    )
    if note is None:
        note = FinancialAccountMonth(account_id=account.id, owner_id=account.owner_id, month=month, not_needed=False)
        db.add(note)
    return note


# --------------------------------------------------------------------------- step 2: the month's documents


def documents(db: Session, owner_query: Query, month: str) -> list[tuple[FileRecord, list[TaxItem]]]:
    """Documents received in *month* from *owner_query* (a scoped ``FileRecord`` query), with their tax entries.

    A stack scan that was cut into its documents is left out: the parts are listed instead.
    """
    part = aliased(FileRecord)
    start, end = month_bounds(month)
    records = (
        owner_query.filter(
            FileRecord.created_at >= start,
            FileRecord.created_at < end,
            FileRecord.is_duplicate.is_(False),
            FileRecord.superseded_by_id.is_(None),
            ~exists().where(part.split_parent_id == FileRecord.id),
        )
        .order_by(FileRecord.created_at, FileRecord.id)
        .limit(MAX_DOCUMENTS)
        .all()
    )
    items: dict[int, list[TaxItem]] = {}
    ids = [int(r.id) for r in records]
    if ids:
        for item in db.query(TaxItem).filter(TaxItem.file_id.in_(ids)).order_by(TaxItem.id).all():
            items.setdefault(int(item.file_id), []).append(item)
    return [(r, items.get(int(r.id), [])) for r in records]


def group_of(record: FileRecord, items: list[TaxItem]) -> str:
    """``tax`` (an entry that is not rejected), ``not_relevant`` (processed, no live entry) or ``unclear``."""
    live = [i for i in items if i.status != "rejected"]
    if live:
        return "unclear" if any(i.status == "suggested" and not i.purpose for i in live) else "tax"
    # While a document is still being read, its metadata holds only notes of the pipeline and no name yet.
    metadata = _metadata(record)
    return "not_relevant" if metadata.get("filename") or metadata.get("title") else "unclear"


def _row(record: FileRecord, items: list[TaxItem]) -> dict[str, Any]:
    metadata = _metadata(record)
    live = [i for i in items if i.status != "rejected"]
    return {
        "file_id": record.id,
        "date": document_date(metadata),
        "sender": _correspondent(record) or "",
        "title": record.document_title or metadata.get("title") or record.original_filename or f"#{record.id}",
        "items": [
            {
                "id": i.id,
                "category": i.category,
                "purpose": i.purpose,
                "project_label": i.project_label,
                "status": i.status,
                "source": i.source,
                "amount_cents": i.amount_cents,
                "reason": i.reason,
                "tax_year": i.tax_year,
            }
            for i in live
        ],  # fmt: skip
        "confirmed": bool(live) and all(i.status == "confirmed" for i in live),
    }


def session(db: Session, owner_query: Query, owner_id: str, month: str) -> dict[str, Any]:
    """All three steps of the page for *month*."""
    rows = documents(db, owner_query, month)
    groups: dict[str, list[dict[str, Any]]] = {g: [] for g in GROUPS}
    for record, items in rows:
        groups[group_of(record, items)].append(_row(record, items))
    by_purpose: dict[str, list[dict[str, Any]]] = {}
    for row in groups["tax"]:
        purpose = next((i["purpose"] for i in row["items"] if i["purpose"]), None) or "private"
        by_purpose.setdefault(purpose, []).append(row)
    accounts = statements(db, owner_id, month)
    state = month_state(db, owner_id, month)
    open_items = sum(1 for row in groups["tax"] if not row["confirmed"])
    payments = overview(db, owner_id, int(month[:4]), month)
    return {
        "month": month,
        "state": state.state if state else "open",
        "closed_at": state.closed_at.isoformat() if state and state.closed_at else None,
        "statements": accounts,
        "tax": [{"purpose": p, "documents": docs} for p, docs in sorted(by_purpose.items())],
        "not_relevant": groups["not_relevant"],
        "unclear": groups["unclear"],
        "summary": {
            "documents": len(rows),
            "tax": len(groups["tax"]),
            "to_confirm": open_items,
            "unclear": len(groups["unclear"]),
            # Payments and receipts (#1606); None while there are no bank lines at all.
            "payments": {k: payments["summary"][k] for k in ("suggested", "missing")}
            if payments["has_lines"]
            else None,
            "missing_statements": [a for a in accounts if a["state"] in ("missing", "uploaded")],
        },
    }


def confirm_group(db: Session, owner_query: Query, month: str, purpose: str, can_edit: Any) -> tuple[int, set[int]]:
    """Confirm the suggested entries with *purpose* on the month's documents; returns (count, file ids).

    Entries without a purpose count as ``private`` here, as on the page.  *can_edit* decides per record.
    """
    changed, files = 0, set()
    for record, items in documents(db, owner_query, month):
        if not can_edit(record):
            continue
        for item in items:
            if item.status != "suggested" or item.advice_out or (item.purpose or "private") != purpose:
                continue
            item.status = "confirmed"
            item.source = "user"
            settle(item)
            changed += 1
            files.add(int(record.id))
    db.commit()
    return changed, files


# --------------------------------------------------------------------------- step 3: closing


def month_state(db: Session, owner_id: str, month: str) -> ReceiptMonth | None:
    """The stored state of a month, or None (= open)."""
    return db.query(ReceiptMonth).filter(ReceiptMonth.owner_id == owner_id, ReceiptMonth.month == month).first()


def close_month(db: Session, owner_query: Query, owner_id: str, month: str, now: dt.datetime | None = None) -> str:
    """Close the month: ``closed`` when nothing is missing, else ``closed_gaps``.  Returns the new state."""
    data = session(db, owner_query, owner_id, month)
    summary = data["summary"]
    gaps = bool(summary["missing_statements"] or summary["unclear"] or summary["to_confirm"])
    row = month_state(db, owner_id, month) or ReceiptMonth(owner_id=owner_id, month=month)
    row.state = "closed_gaps" if gaps else "closed"
    row.closed_at = now or dt.datetime.now(dt.timezone.utc)
    db.add(row)
    db.commit()
    return str(row.state)


def reopen_month(db: Session, owner_id: str, month: str) -> str:
    """Undo closing."""
    row = month_state(db, owner_id, month)
    if row is not None:
        row.state = "open"
        row.closed_at = None
        db.commit()
    return "open"


# --------------------------------------------------------------------------- reminder


def reminder_of(db: Session, owner_id: str) -> ReceiptReminder | None:
    """The person's reminder setting, or None (= off)."""
    return db.query(ReceiptReminder).filter(ReceiptReminder.owner_id == owner_id).first()


def reminder_view(row: ReceiptReminder | None, today: dt.date | None = None) -> dict[str, Any]:
    """The setting as the API shows it, with the next date when it is on."""
    today = today or dt.date.today()
    enabled = bool(row and row.enabled)
    weekday = row.weekday if row else DEFAULT_WEEKDAY
    week = row.week if row else DEFAULT_WEEK
    upcoming = next_reminder(weekday, week, today) if enabled else None
    return {"enabled": enabled, "weekday": weekday, "week": week, "next": upcoming.isoformat() if upcoming else None}


def save_reminder(db: Session, owner_id: str, enabled: bool, weekday: int, week: int) -> ReceiptReminder:
    """Store the setting.

    Raises:
        ValueError: On a weekday outside 0..6 or a week outside 1..5.
    """
    if not 0 <= weekday <= 6 or not 1 <= week <= LAST_WEEK:
        raise ValueError("weekday 0-6, week 1-5")
    row = reminder_of(db, owner_id) or ReceiptReminder(owner_id=owner_id)
    row.enabled, row.weekday, row.week = bool(enabled), weekday, week
    db.add(row)
    db.commit()
    return row


def reminder_day(year: int, month: int, weekday: int, week: int) -> dt.date:
    """The date of the *week*-th *weekday* of a month (week 5 = the last one)."""
    days = [d for d in calendar.Calendar().itermonthdates(year, month) if d.month == month and d.weekday() == weekday]
    return days[-1] if week >= LAST_WEEK else days[min(week, len(days)) - 1]


def next_reminder(weekday: int, week: int, today: dt.date) -> dt.date:
    """The next reminder day from *today* on (today included)."""
    day = reminder_day(today.year, today.month, weekday, week)
    if day >= today:
        return day
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return reminder_day(year, month, weekday, week)


def due_reminders(db: Session, today: dt.date) -> list[ReceiptReminder]:
    """Switched-on reminders whose day is *today* and that did not go out for this session month yet."""
    month = previous_month(today)
    return [
        row
        for row in db.query(ReceiptReminder).filter(ReceiptReminder.enabled.is_(True)).all()
        if reminder_day(today.year, today.month, row.weekday, row.week) == today and row.last_sent_month != month
    ]


def _email_targets(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """Active mail targets of the owner that did not switch this event off."""
    from app.models import UserNotificationPreference, UserNotificationTarget
    from app.utils.user_notification import EVENT_RECEIPT_SESSION

    configs: list[dict[str, Any]] = []
    if not feature_enabled("notification_channels"):
        return configs
    for target in (
        db.query(UserNotificationTarget)
        .filter(
            UserNotificationTarget.owner_id == owner_id,
            UserNotificationTarget.channel_type == "email",
            UserNotificationTarget.is_active.is_(True),
        )
        .all()
    ):
        pref = (
            db.query(UserNotificationPreference)
            .filter(
                UserNotificationPreference.owner_id == owner_id,
                UserNotificationPreference.event_type == EVENT_RECEIPT_SESSION,
                UserNotificationPreference.channel_type == "email",
                UserNotificationPreference.target_id == target.id,
            )
            .first()
        )
        if pref is not None and not pref.is_enabled:
            continue
        try:
            config = json.loads(target.config or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(config, dict):
            configs.append(config)
    return configs


def reminder_text(db: Session, owner_id: str, month: str, locale: str | None, base_url: str) -> tuple[str, str]:
    """Subject and body of the reminder: the accounts whose statement is still missing, and the link."""
    from app.utils.i18n import translate

    # Names only: account numbers, also shortened ones, never go into a mail or a notification.
    names = [
        a["label"] or " ".join([a["institution"], translate(f"financial_accounts.kind_{a['kind']}", locale)]).strip()
        for a in statements(db, owner_id, month)
        if a["state"] in ("missing", "uploaded")
    ]
    title = translate("receipts.reminder_title", locale, month=month)
    lines = [translate("receipts.reminder_intro", locale, month=month)]
    if names:
        lines.append(translate("receipts.reminder_missing", locale, month=month) + " " + ", ".join(names))
    lines.append(f"{base_url.rstrip('/')}/receipts/{month}")
    return title, "\n".join(lines)


def send_reminders(db: Session, today: dt.date, base_url: str) -> int:
    """Send today's reminders (in-app notice and mail) and mark them; returns how many owners got one."""
    from app.models import UserProfile
    from app.utils.user_notification import (
        EVENT_RECEIPT_SESSION,
        _send_email_notification,
        create_in_app_notification,
    )

    month = previous_month(today)
    sent = 0
    for row in due_reminders(db, today):
        try:
            profile = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == row.owner_id).first()
            locale = profile[0] if profile else None
            title, body = reminder_text(db, row.owner_id, month, locale, base_url)
            create_in_app_notification(row.owner_id, EVENT_RECEIPT_SESSION, title, body)
            for config in _email_targets(db, row.owner_id):
                try:
                    _send_email_notification(config, title, body)
                except Exception:  # noqa: BLE001 - one broken mail target must not stop the others
                    logger.warning("Receipts reminder mail failed for one target")
        except Exception as exc:  # noqa: BLE001 - one owner must not stop the others
            logger.warning("Receipts reminder failed for one owner: %s", type(exc).__name__)
            continue
        row.last_sent_month = month
        db.commit()
        sent += 1
    return sent


def calendar_lines(db: Session, owner_id: str, base_url: str, stamp: str, today: dt.date | None = None) -> list[str]:
    """The next reminder as an all-day event for the calendar feed; nothing when the reminder is off."""
    from app.utils.i18n import translate

    row = reminder_of(db, owner_id)
    if row is None or not row.enabled:
        return []
    day = next_reminder(row.weekday, row.week, today or dt.date.today())
    month = previous_month(day)
    url = f"{base_url.rstrip('/')}/receipts/{month}"
    return [
        "BEGIN:VEVENT",
        f"UID:receipts-{month}@docuelevate",
        f"DTSTAMP:{stamp}",
        f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
        f"DTEND;VALUE=DATE:{day + dt.timedelta(days=1):%Y%m%d}",
        f"SUMMARY:{translate('receipts.calendar_title', None, month=month)}",
        f"DESCRIPTION:{url}",
        f"URL:{url}",
        "TRANSP:TRANSPARENT",
        "END:VEVENT",
    ]
