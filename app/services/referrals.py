"""Recommend DocuElevate: whoever brings somebody who becomes a paying customer gets one month free.

How it goes:

1. A person shares their link ``/r/<code>``. DocuElevate itself sends nothing to anybody, because a recommendation
   that the service mails to strangers counts as advertising without consent.
2. Somebody creates an account through that link and gets the normal trial. The recommendation is noted (``joined``).
3. Their first real payment arrives (``invoice.paid`` with an amount). The recommendation is ``paid``.
4. After ``HOLD_DAYS``, if the subscription still runs, the Tribe of the person who recommended gets a month
   (``rewarded``): a trial ends a month later, a paid plan is charged a month later. Otherwise it is ``void``.

``REFERRAL_PROGRAM_ENABLED`` opens the page and the links. Switching it off takes no month away that somebody has
earned already. The person who recommended never learns who came.
"""

from __future__ import annotations

import calendar
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import stripe
from fastapi import Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Referral, ReferralCode, TribeMembership, TribeSubscription, UserProfile
from app.utils.tribe_subscriptions import ACTIVE, ENDED, TRIAL, subscriptions_of, tribe_billing_enabled

logger = logging.getLogger(__name__)

JOINED, PAID, REWARDED, VOID = "joined", "paid", "rewarded", "void"

#: Days between the first payment and the free month: the time in which a consumer can withdraw.
HOLD_DAYS = 14
#: Free months one person can get within 365 days. Further ones wait.
MAX_PER_YEAR = 12

#: Session entry with the code of the link a visitor came through.
SESSION_KEY = "referral_code"
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
#: Entry in the metadata of a Stripe subscription: the last recommendation it got a month for.
_MARK = "docuelevate_referral"


def program_open() -> bool:
    """Return whether people can recommend DocuElevate on this installation."""
    return bool(settings.referral_program_enabled) and tribe_billing_enabled()


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _month_later(value: datetime) -> datetime:
    year, month = (value.year + 1, 1) if value.month == 12 else (value.year, value.month + 1)
    return value.replace(year=year, month=month, day=min(value.day, calendar.monthrange(year, month)[1]))


# ---------------------------------------------------------------------------
# The link
# ---------------------------------------------------------------------------


def code_of(db: Session, owner_id: str) -> str:
    """Return the code of a person, made on first use. Commits."""
    for _attempt in range(5):
        row = db.get(ReferralCode, owner_id)
        if row is not None:
            return str(row.code)
        db.add(ReferralCode(owner_id=owner_id, code="".join(secrets.choice(_ALPHABET) for _ in range(8))))
        try:
            db.commit()
        except IntegrityError:  # opened twice at once, or the code exists already
            db.rollback()
    raise RuntimeError("could not create a referral code")


def remember_link(request: Request, db: Session, code: str) -> bool:
    """Keep the *code* of an opened link for this browser. Returns whether it is a valid one."""
    if not program_open() or db.query(ReferralCode.owner_id).filter(ReferralCode.code == code).first() is None:
        return False
    request.session[SESSION_KEY] = code
    return True


def came_through_link(request: Request) -> bool:
    """Return whether this visitor opened somebody's link before."""
    return program_open() and isinstance(request.session.get(SESSION_KEY), str)


# ---------------------------------------------------------------------------
# Somebody joins
# ---------------------------------------------------------------------------


def _mailbox(address: str | None) -> str | None:
    """Return the mailbox behind an address, so ``me+2@example.com`` is the same person as ``me@example.com``."""
    if not address or "@" not in address:
        return None
    name, _at, domain = address.strip().casefold().rpartition("@")
    name = name.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        name, domain = name.replace(".", ""), "gmail.com"
    return f"{name}@{domain}"


def note_new_account(request: Request, db: Session, owner_id: str, email: str | None) -> Referral | None:
    """Note through whose link a new account came. The caller commits.

    Recommending oneself with a second address of the same mailbox does not count.
    """
    if not came_through_link(request):
        return None
    referrer = db.query(ReferralCode.owner_id).filter(ReferralCode.code == request.session[SESSION_KEY]).scalar()
    if referrer is None or referrer == owner_id:
        return None
    contact = db.query(UserProfile.contact_email).filter(UserProfile.user_id == referrer).scalar()
    own = {_mailbox(referrer), _mailbox(contact)} - {None}
    if own & {_mailbox(owner_id), _mailbox(email)}:
        logger.info("Ignored a referral between two addresses of one mailbox")
        return None
    if db.query(Referral.id).filter(Referral.referred_id == owner_id).first() is not None:
        return None
    row = Referral(owner_id=referrer, referred_id=owner_id, state=JOINED)
    db.add(row)
    return row


def note_new_sign_in(request: Request, db: Session, user_data: dict[str, Any]) -> None:
    """Do :func:`note_new_account` for an account that a provider sign-in just created. Commits and never raises."""
    from app.utils.user_scope import _owner_id_from_user

    try:
        owner_id = _owner_id_from_user(user_data)
        if owner_id and note_new_account(request, db, str(owner_id), user_data.get("email")) is not None:
            db.commit()
    except Exception:  # noqa: BLE001 - a missing referral must not break the sign-in
        db.rollback()
        logger.exception("Could not note the referral of a new account")


# ---------------------------------------------------------------------------
# They pay, and the month
# ---------------------------------------------------------------------------


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def note_payment(db: Session, invoice: Any, now: datetime | None = None) -> bool:
    """Mark the recommendation of a new customer as paid when this is their first real payment. Commits.

    Invoices over 0, which Stripe writes during a trial, do not count. Neither does a payment for a Tribe that existed
    before, or that the person who recommended is in: then nobody new became a customer.
    """
    if not (_get(invoice, "amount_paid") or 0) > 0:
        return False
    customer = _get(invoice, "customer")
    customer_id = customer if customer is None or isinstance(customer, str) else _get(customer, "id")
    if not customer_id:
        return False
    package = db.query(TribeSubscription).filter(TribeSubscription.stripe_customer_id == customer_id).first()
    if package is None or not package.contact_id:
        return False
    row = (
        db.query(Referral)
        .filter(Referral.referred_id == package.contact_id, Referral.state == JOINED)
        .with_for_update()
        .first()
    )
    if row is None:
        return False
    in_that_tribe = db.query(TribeMembership.id).filter(
        TribeMembership.tribe_id == package.tribe_id, TribeMembership.user_id == row.owner_id
    )
    is_older = _utc(package.created_at) < _utc(row.created_at) - timedelta(days=1)
    row.state = VOID if is_older or in_that_tribe.first() is not None else PAID
    row.paid_at = now or datetime.now(timezone.utc)
    db.commit()
    logger.info("Referral %s is now %s", row.id, row.state)
    return row.state == PAID


def _still_pays(db: Session, referred_id: str | None) -> bool:
    if not referred_id:
        return False
    return (
        db.query(TribeSubscription.tribe_id)
        .filter(
            TribeSubscription.contact_id == referred_id,
            TribeSubscription.status == ACTIVE,
            TribeSubscription.stripe_subscription_id.is_not(None),
        )
        .first()
        is not None
    )


def _package_for_month(db: Session, owner_id: str) -> TribeSubscription | None:
    """Return the package that gets the free month: the one the person pays for, else the one that counts for them."""
    usable = [
        row
        for row in subscriptions_of(db, owner_id)
        if row.status != ENDED and not row.free_of_charge and (row.status == TRIAL or row.stripe_subscription_id)
    ]
    usable.sort(key=lambda row: not (row.contact_id == owner_id and row.stripe_subscription_id))
    return usable[0] if usable else None


def _postpone_payment(client: stripe.StripeClient, subscription_id: str, referral_id: int) -> bool:
    """Move the next payment of a Stripe subscription by one month, without charging or refunding anything now.

    The mark in the metadata is written with the same request, so a repeated run after a crash gives no second month.
    """
    found = client.subscriptions.retrieve(subscription_id)
    if str(_get(_get(found, "metadata") or {}, _MARK)) == str(referral_id):
        return True
    if (
        _get(found, "status") not in ("active", "trialing")
        or _get(found, "cancel_at_period_end")
        or _get(found, "cancel_at")
    ):
        return False  # a failed payment or a cancellation: the month waits
    items = _get(_get(found, "items") or {}, "data") or []
    # Since API version 2025-03-31 the period belongs to the item.
    end = (_get(items[0], "current_period_end") if items else None) or _get(found, "current_period_end")
    if not end:
        logger.error("Stripe subscription %s has no end of its period", subscription_id)
        return False
    next_payment = _month_later(datetime.fromtimestamp(int(end), timezone.utc))
    client.subscriptions.update(
        subscription_id,
        params={
            "trial_end": int(next_payment.timestamp()),
            "proration_behavior": "none",
            "metadata": {_MARK: str(referral_id)},
        },
    )
    return True


def _give_month(db: Session, package: TribeSubscription, referral_id: int, now: datetime) -> bool:
    """Give *package* a free month. Returns ``False`` when that is not possible at the moment."""
    if package.stripe_subscription_id:
        from app.api.billing import _get_stripe

        client = _get_stripe()
        return client is not None and _postpone_payment(client, str(package.stripe_subscription_id), referral_id)
    if package.status != TRIAL or package.trial_ends_at is None:
        return False
    package.trial_ends_at = _month_later(max(_utc(package.trial_ends_at), now))
    package.reminder_stage = 0  # the reminders come again before the new end
    return True


def give_months(db: Session, now: datetime | None = None) -> dict[str, int]:
    """Give the free months that are due. Safe to run as often as you like."""
    result = {"given": 0, "void": 0, "waiting": 0}
    if not tribe_billing_enabled():
        return result
    now = now or datetime.now(timezone.utc)
    due = db.query(Referral.id).filter(Referral.state == PAID, Referral.paid_at <= now - timedelta(days=HOLD_DAYS))
    for referral_id in [row[0] for row in due.order_by(Referral.paid_at, Referral.id)]:
        try:
            result[_settle(db, referral_id, now)] += 1
        except Exception as exc:  # noqa: BLE001 - one recommendation must not stop the others
            db.rollback()
            result["waiting"] += 1
            logger.error("Free month for referral %s failed, next try tomorrow: %s", referral_id, type(exc).__name__)
    return result


def _settle(db: Session, referral_id: int, now: datetime) -> str:
    row = db.query(Referral).filter(Referral.id == referral_id).populate_existing().with_for_update().one()
    if row.state != PAID:  # another run was faster
        db.rollback()
        return "waiting"
    if not row.checked_at:
        # Looked at once: a month that waits for a plan of the person who recommended is not lost later.
        if not _still_pays(db, row.referred_id):
            row.state = VOID
            db.commit()
            return "void"
        row.checked_at = now
        db.commit()
        db.refresh(row, with_for_update=True)
        if row.state != PAID:
            db.rollback()
            return "waiting"
    owner_id = str(row.owner_id)
    last_year = db.query(Referral).filter(Referral.owner_id == owner_id, Referral.rewarded_at > now - timedelta(365))
    found = _package_for_month(db, owner_id) if last_year.count() < MAX_PER_YEAR else None
    package = (
        db.query(TribeSubscription)
        .filter(TribeSubscription.tribe_id == found.tribe_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
        if found is not None
        else None
    )
    if package is None or not _give_month(db, package, referral_id, now):
        db.rollback()
        return "waiting"
    row.state = REWARDED
    row.rewarded_at = now
    db.commit()
    _tell(db, owner_id)
    return "given"


def _tell(db: Session, owner_id: str) -> None:
    from app.utils.i18n import translate
    from app.utils.user_notification import EVENT_TRIBE_PLAN, create_in_app_notification

    locale = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).scalar() or "en"
    create_in_app_notification(
        owner_id=owner_id,
        event_type=EVENT_TRIBE_PLAN,
        title=translate("referral.given_title", locale),
        message=translate("referral.given_body", locale),
    )


# ---------------------------------------------------------------------------
# Views and deletion
# ---------------------------------------------------------------------------


def overview(db: Session, owner_id: str, now: datetime | None = None) -> list[dict[str, Any]]:
    """Return the recommendations of a person, newest first: date and state, never who it was."""
    now = now or datetime.now(timezone.utc)
    rows = db.query(Referral).filter(Referral.owner_id == owner_id).order_by(Referral.id.desc()).all()
    result = []
    for row in rows:
        due = _utc(row.paid_at) + timedelta(days=HOLD_DAYS) if row.state == PAID else None
        state = "waiting" if due is not None and due <= now else str(row.state)
        result.append({"joined": row.created_at, "state": state, "date": row.rewarded_at or due})
    return result


def forget_person(db: Session, owner_id: str) -> None:
    """Remove a deleted account from the recommendations of others. Its own ones go with it. The caller commits."""
    db.query(Referral).filter(Referral.referred_id == owner_id).update(
        {Referral.referred_id: None}, synchronize_session=False
    )
