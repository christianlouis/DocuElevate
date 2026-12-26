"""Reminders for dates and payments found in documents (#1525).

Once a day, from 07:00 in the instance time zone, every owner gets at most one message that lists the
open facts due in 7 days, due tomorrow, due today, and those that became overdue yesterday. The message
text differs by channel: the in-app notice and the mail carry date, label, amount and correspondent; the push
carries counts only, because a lock screen is not the place for details. Which reminders went out is stored on
the fact, so a restart or a second run on the same day sends nothing twice.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentFact, FileRecord, UserNotificationPreference, UserNotificationTarget, UserProfile
from app.utils.attention_push import push_enabled
from app.utils.document_facts import fact_to_dict
from app.utils.features import feature_enabled
from app.utils.i18n import translate
from app.utils.notification_plan import digest_address, plan_of
from app.utils.user_notification import (
    EVENT_FACT_DUE,
    _send_email_notification,
    create_in_app_notification,
)

logger = logging.getLogger(__name__)

REMINDER_HOUR = 7
MAX_LISTED = 5
# A fact the model was less sure about than this is listed with "please check" and never starts the 7 day reminder.
MIN_CONFIDENCE_FOR_LEAD = 60
# Preference channel types that switch a lead time off ("lead_7d", "lead_1d"); on by default.
LEAD_CHANNELS = {"7d": "lead_7d", "1d": "lead_1d"}
_COLUMN = {"7d": "reminded_7d", "1d": "reminded_1d", "due": "reminded_due", "overdue": "reminded_overdue"}
_ORDER = ("overdue", "due", "1d", "7d")


@dataclass
class Reminder:
    """One fact that is part of today's message for its owner."""

    kind: str
    fact: DocumentFact
    correspondent: str | None


def instance_now(now: dt.datetime | None = None) -> dt.datetime:
    """Return the current time in the instance time zone (falls back to UTC for an unknown zone)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        zone = ZoneInfo(settings.reminder_time_zone)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown REMINDER_TIME_ZONE, using UTC")
        zone = ZoneInfo("UTC")
    return now.astimezone(zone)


def _kind_for(due: dt.date, today: dt.date) -> str | None:
    offset = (due - today).days
    return {7: "7d", 1: "1d", 0: "due", -1: "overdue"}.get(offset)


def _correspondent(record: FileRecord) -> str | None:
    try:
        meta = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return None
    value = meta.get("correspondent") if isinstance(meta, dict) else None
    return value if isinstance(value, str) and value.strip().lower() != "unknown" else None


def _lead_off(db: Session, owner_id: str) -> set[str]:
    """Lead times the owner switched off on the notification preferences page."""
    rows = (
        db.query(UserNotificationPreference.channel_type)
        .filter(
            UserNotificationPreference.owner_id == owner_id,
            UserNotificationPreference.event_type == EVENT_FACT_DUE,
            UserNotificationPreference.channel_type.in_(LEAD_CHANNELS.values()),
            UserNotificationPreference.is_enabled.is_(False),
        )
        .all()
    )
    off = {row[0] for row in rows}
    return {lead for lead, channel in LEAD_CHANNELS.items() if channel in off}


def collect(db: Session, today: dt.date, *, again: bool = False) -> dict[str, list[Reminder]]:
    """Group the reminders that are due today by owner. Nothing is sent or marked here.

    With *again* those that went out already are included: the daily mail (#1587) lists them as well.
    """
    window = [today + dt.timedelta(days=offset) for offset in (7, 1, 0, -1)]
    query = (
        db.query(DocumentFact, FileRecord)
        .join(FileRecord, DocumentFact.file_id == FileRecord.id)
        .filter(
            DocumentFact.status == "open",
            DocumentFact.due_date.in_(window),
            DocumentFact.owner_id.isnot(None),
            DocumentFact.owner_id == FileRecord.owner_id,
        )
    )
    rows = query.order_by(DocumentFact.due_date, DocumentFact.id).all()
    from app.services.payment_reminders import replaced_payments
    from app.services.same_tasks import group, load

    replaced = replaced_payments(db) if rows else frozenset()
    facts = {fact.id: fact for fact, _ in rows}
    same = group(load(db, query.filter(DocumentFact.id.notin_(replaced)))) if rows else []
    first = {some[0].id: [facts[one.id] for one in some] for some in same}
    off_cache: dict[str, set[str]] = {}
    grouped: dict[str, list[Reminder]] = {}
    for fact, record in rows:
        kind = _kind_for(fact.due_date, today)
        if kind is None or fact.id not in first:
            continue  # a payment reminder or another letter stands for it
        if not again and any(getattr(one, _COLUMN[kind]) is not None for one in first[fact.id]):
            continue
        if kind == "7d" and fact.confidence is not None and fact.confidence < MIN_CONFIDENCE_FOR_LEAD:
            continue
        owner = fact.owner_id
        if kind in LEAD_CHANNELS and kind in off_cache.setdefault(owner, _lead_off(db, owner)):
            continue
        grouped.setdefault(owner, []).append(Reminder(kind, fact, _correspondent(record)))
    for items in grouped.values():
        items.sort(key=lambda item: (_ORDER.index(item.kind), item.fact.due_date, item.fact.id))
    return grouped


def _line(item: Reminder, locale: str | None) -> str:
    data = fact_to_dict(item.fact)
    parts: list[str] = [str(data["due_date"] or ""), str(item.fact.label)]
    if item.fact.amount_cents is not None:
        parts.append(f"{item.fact.amount_cents / 100:.2f} {item.fact.currency or ''}".strip())
    if item.correspondent:
        parts.append(item.correspondent)
    text = " · ".join(part for part in parts if part)
    if item.fact.confidence is not None and item.fact.confidence < MIN_CONFIDENCE_FOR_LEAD:
        text += f" ({translate('reminders.check', locale)})"
    return text


def detail_text(items: list[Reminder], locale: str | None) -> str:
    """Return the message for the in-app notice and the mail: up to five items, then "and n more"."""
    lines: list[str] = []
    listed = 0
    for kind in _ORDER:
        group = [item for item in items if item.kind == kind][: MAX_LISTED - listed]
        if not group:
            continue
        lines.append(translate(f"reminders.section_{kind}", locale))
        lines.extend(f"- {_line(item, locale)}" for item in group)
        listed += len(group)
    if len(items) > listed:
        lines.append(translate("reminders.more", locale, count=len(items) - listed))
    base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    lines.append(translate("reminders.link", locale, url=f"{base}/upcoming"))
    return "\n".join(lines)


def _email_targets(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """Active mail targets; mail is on by default unless the owner switched this event off for the target."""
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
                UserNotificationPreference.event_type == EVENT_FACT_DUE,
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


def language_of_owner(db: Session, owner_id: str) -> str | None:
    """Return the language an owner chose in the profile, if any."""
    profile = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).first()
    return profile[0] if profile else None


def notify_owner(db: Session, owner_id: str, *, title: str, detail: str, push_key: str, count: int) -> None:
    """Send one message through the channels an owner chose for dates and payments.

    The in-app notice and the mail carry *detail*. The push carries the text *push_key* with the *count* only.
    """
    create_in_app_notification(owner_id=owner_id, event_type=EVENT_FACT_DUE, title=title, message=detail)
    # The daily mail lists the same dates; nobody gets two mails about them (#1587).
    configs = [] if digest_address(db, plan_of(db, owner_id)) else _email_targets(db, owner_id)
    for config in configs:
        try:
            _send_email_notification(config, title, detail)
        except Exception:  # noqa: BLE001 - one broken mail target must not stop the others
            logger.warning("Reminder mail failed for one target")
    if push_enabled(db, owner_id, EVENT_FACT_DUE):
        from app.utils.branding import brand_for_owner, named
        from app.utils.push_notification import send_push_to_owner

        with named(brand_for_owner(db, owner_id)):  # the text says "Open DocuElevate"
            body = translate(push_key, language_of_owner(db, owner_id), count=count)
        send_push_to_owner(
            owner_id=owner_id,
            title=title,
            body=body,
            data={"event_type": EVENT_FACT_DUE},
        )


def _send(db: Session, owner_id: str, items: list[Reminder]) -> None:
    locale = language_of_owner(db, owner_id)
    count = len(items)
    suffix = "one" if count == 1 else "many"
    title = translate(f"reminders.title_{suffix}", locale, count=count)
    detail = detail_text(items, locale)
    notify_owner(db, owner_id, title=title, detail=detail, push_key=f"reminders.push_{suffix}", count=count)


def send_due_reminders(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Send today's reminders and mark them. Safe to run more than once a day. Returns counts only."""
    local = instance_now(now)
    if local.hour < REMINDER_HOUR:
        return {"owners": 0, "facts": 0}
    stamp = dt.datetime.now(dt.timezone.utc)
    owners = facts = 0
    for owner_id, items in collect(db, local.date()).items():
        try:
            _send(db, owner_id, items)
        except Exception:  # noqa: BLE001 - one owner must not stop the others
            logger.exception("Reminder for one owner failed")
            continue
        for item in items:
            setattr(item.fact, _COLUMN[item.kind], stamp)
        db.commit()
        owners += 1
        facts += len(items)
    return {"owners": owners, "facts": facts}
