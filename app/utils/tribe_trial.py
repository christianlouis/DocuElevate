"""The end of a trial and what follows (#1504).

A daily run moves every package along its timeline and tells the Tribe admins, by mail and in the app:

* 7 days before, 1 day before, and on the day the trial ends,
* the day after, without a payment, the Tribe can only read: everything stays, nothing new comes in,
* 60 and 83 days later a warning, and after 90 days the offer to export the documents and delete the account.

Nothing is ever deleted here. ``reminder_stage`` holds the last step that went out, so a step is never repeated, and
after a gap only the latest one is sent. Without Stripe nobody could pay, so then no trial ends.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import TribeSubscription
from app.utils.fact_reminders import instance_now
from app.utils.tribe_scope import personal_tribe_id
from app.utils.tribe_subscriptions import (
    ENDED,
    TRIAL,
    billing_subscription,
    notify_admins,
    set_status,
    subscriptions_of,
    tribe_billing_enabled,
)

logger = logging.getLogger(__name__)

#: (days left, stage, text) of a trial, latest first.
_TRIAL_STEPS = ((0, 3, "trial_today"), (1, 2, "trial_tomorrow"), (7, 1, "trial_week"))
#: (days since the end, stage, text) of an ended package, latest first.
_ENDED_STEPS = ((90, 3, "ended_offer"), (83, 2, "ended_warning"), (60, 1, "ended_warning"))
OFFER_AFTER_DAYS = 90
BANNER_DAYS = 7


def _day(value: dt.datetime) -> dt.date:
    aware = value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    return instance_now(aware).date()


def days_left(subscription: TribeSubscription, today: dt.date) -> int | None:
    """Return the days until the trial ends (0 = today), or ``None`` when no trial runs out."""
    if subscription.status != TRIAL or subscription.free_of_charge or subscription.trial_ends_at is None:
        return None
    return (_day(subscription.trial_ends_at) - today).days


def lifecycle_enabled() -> bool:
    """Return whether trials end on this installation."""
    return tribe_billing_enabled() and bool(settings.stripe_secret_key)


def _step(subscription: TribeSubscription, today: dt.date) -> tuple[int, str, int] | None:
    """Return stage, text and days of the message that is due, whether or not it went out already."""
    left = days_left(subscription, today)
    if left is not None:
        return next(((stage, key, left) for days, stage, key in _TRIAL_STEPS if left <= days), None)
    if subscription.status != ENDED or subscription.ended_at is None:
        return None
    since = (today - _day(subscription.ended_at)).days
    return next(((stage, key, OFFER_AFTER_DAYS - since) for days, stage, key in _ENDED_STEPS if since >= days), None)


def _has_other_package(db: Session, subscription: TribeSubscription) -> bool:
    """Return whether this is the Solo Tribe of somebody who is in a Tribe with a running package anyway."""
    contact = subscription.contact_id
    if not contact or subscription.tribe_id != personal_tribe_id(str(contact)):
        return False
    others = subscriptions_of(db, str(contact))
    return any(row.tribe_id != subscription.tribe_id and row.status != ENDED for row in others)


def run_daily(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Send the messages that are due and end trials that ran out. Safe to run as often as you like."""
    result = {"reminded": 0, "ended": 0}
    if not lifecycle_enabled():
        return result
    now = now or dt.datetime.now(dt.timezone.utc)
    today = instance_now(now).date()
    ids = db.query(TribeSubscription.tribe_id).filter(
        TribeSubscription.status.in_((TRIAL, ENDED)), TribeSubscription.free_of_charge.is_(False)
    )
    for tribe_id in [row[0] for row in ids]:
        try:
            _advance(db, tribe_id, now, today, result)
        except Exception:  # noqa: BLE001 - one Tribe must not stop the others
            db.rollback()
            logger.exception("Trial step failed for Tribe %s", tribe_id)
    return result


def _advance(db: Session, tribe_id: str, now: dt.datetime, today: dt.date, result: dict[str, int]) -> None:
    # Locked and read again, so a payment that arrives at the same moment is not overwritten.
    subscription = (
        db.query(TribeSubscription)
        .filter(TribeSubscription.tribe_id == tribe_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if subscription is None:
        return
    left = days_left(subscription, today)
    if left is not None and left < 0:
        set_status(subscription, ENDED, now)
        db.commit()
        result["ended"] += 1
        return
    step = _step(subscription, today)
    if step is None or step[0] <= subscription.reminder_stage:
        db.rollback()  # nothing to do, let go of the row
        return
    stage, key, days = step
    subscription.reminder_stage = stage
    silent = _has_other_package(db, subscription)
    db.commit()  # marked first: a missing reminder is better than a repeated one
    if not silent:
        notify_admins(db, tribe_id, key, mail=True, days=days)
        result["reminded"] += 1


def page_notice(db: Session, owner_id: str | None, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """Return the banner for the web pages: the last week of a trial for admins, the read-only state for everyone."""
    if not owner_id or not tribe_billing_enabled():
        return None
    from app.utils.tribe_inbox import admins

    subscription = billing_subscription(db, owner_id)
    if subscription is None or subscription.free_of_charge:
        return None
    can_manage = owner_id in admins(db, str(subscription.tribe_id))
    if subscription.status == ENDED:
        return {"kind": "ended", "can_manage": can_manage}
    left = days_left(subscription, instance_now(now).date())
    if left is None or left > BANNER_DAYS or not can_manage or not lifecycle_enabled():
        return None
    return {"kind": "trial", "days": max(left, 0), "can_manage": True}
