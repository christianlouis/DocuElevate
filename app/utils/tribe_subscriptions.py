"""Packages per Tribe (#1503): which Tribe pays for a document, its seats and its fair-use number.

Everything here is off until ``TRIBE_BILLING_ENABLED`` is on. Even then a Tribe only has a package when it has a row
in ``tribe_subscriptions``; people whose Tribes have none keep the plan of their own account.

Which Tribe a document counts for says nothing about who may see it. That stays with ``FileRecord.tribe_id`` and
``FileRecord.is_private``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    FileRecord,
    Tribe,
    TribeInvitation,
    TribeMembership,
    TribeSubscription,
    UserProfile,
)
from app.utils.features import home_mode
from app.utils.local_auth import send_plan_mail
from app.utils.tribe_scope import ensure_personal_scope, personal_tribe_id, tribe_display_name

logger = logging.getLogger(__name__)

TRIAL = "trial"
ACTIVE = "active"
ENDED = "ended"

#: Above this share of the fair-use number the Tribe admins get a note; above ``PAUSE_AT`` new uploads wait.
NOTE_AT = 1.0
PAUSE_AT = 1.5
WINDOW = timedelta(days=30)


class PlanChangeError(ValueError):
    """A package change that is not possible. The message is a translation key below ``tribe_plan``."""


def tribe_billing_enabled() -> bool:
    """Return whether packages belong to Tribes on this installation."""
    return bool(settings.tribe_billing_enabled and settings.multi_user_enabled) and not home_mode()


def get_subscription(db: Session, tribe_id: str | None) -> TribeSubscription | None:
    """Return the package of a Tribe, or ``None`` when it has none."""
    return db.get(TribeSubscription, tribe_id) if tribe_id else None


def _document_limit(db: Session, subscription: TribeSubscription) -> int:
    from app.utils.subscription import get_tier

    return int(get_tier(str(subscription.plan_id), db)["monthly_upload_limit"])


def _size_key(db: Session, subscription: TribeSubscription) -> tuple[bool, float]:
    """Sort key: a running package beats an ended one, then the larger one wins (0 = no limit)."""
    return subscription.status != ENDED, _document_limit(db, subscription) or float("inf")


def subscriptions_of(db: Session, owner_id: str) -> list[TribeSubscription]:
    """Return the packages of all Tribes *owner_id* is a member of, the one that counts by default first."""
    rows = (
        db.query(TribeSubscription)
        .join(TribeMembership, TribeMembership.tribe_id == TribeSubscription.tribe_id)
        .filter(TribeMembership.user_id == owner_id)
        .order_by(TribeSubscription.tribe_id)
        .all()
    )
    return sorted(rows, key=lambda row: _size_key(db, row), reverse=True)


def billing_subscription(
    db: Session, owner_id: str | None, source_integration_id: int | None = None, filing_tribe_id: str | None = None
) -> TribeSubscription | None:
    """Return the package that a document of *owner_id* counts against, or ``None`` for the account's own plan.

    A document from a Tribe's shared source counts for that Tribe, an upload for the Tribe it goes to
    (*filing_tribe_id*). For everything else the Tribe the person is working in counts, and without a choice the
    larger package.
    """
    if not owner_id or not tribe_billing_enabled():
        return None
    from app.utils.tribe_inbox import tribe_of_source

    source_tribe = tribe_of_source(db, source_integration_id, owner_id)
    if source_tribe is not None:
        found = get_subscription(db, str(source_tribe.id))
        if found is not None:
            return found
    candidates = subscriptions_of(db, owner_id)
    if not candidates:
        return None
    active = filing_tribe_id or db.query(UserProfile.active_tribe_id).filter(UserProfile.user_id == owner_id).scalar()
    # An ended package of the chosen Tribe does not stop somebody who has a running one elsewhere.
    return next((row for row in candidates if row.tribe_id == active and row.status != ENDED), candidates[0])


def billing_tribe_id(
    db: Session, owner_id: str | None, source_integration_id: int | None = None, filing_tribe_id: str | None = None
) -> str | None:
    """Return the value for ``FileRecord.billing_tribe_id`` of a new document."""
    subscription = billing_subscription(db, owner_id, source_integration_id, filing_tribe_id)
    return str(subscription.tribe_id) if subscription is not None else None


# ---------------------------------------------------------------------------
# Seats
# ---------------------------------------------------------------------------


def seats_used(db: Session, tribe_id: str, *, without_invitee: str | None = None) -> int:
    """Count the members plus the open invitations of people who are not members yet."""
    members = {row[0] for row in db.query(TribeMembership.user_id).filter(TribeMembership.tribe_id == tribe_id)}
    invited = {
        row[0]
        for row in db.query(TribeInvitation.invitee_id).filter(
            TribeInvitation.tribe_id == tribe_id,
            TribeInvitation.accepted_at.is_(None),
            TribeInvitation.revoked_at.is_(None),
            TribeInvitation.expires_at > datetime.now(timezone.utc),
        )
    }
    return len(members | (invited - {without_invitee}))


def max_seats(db: Session, subscription: TribeSubscription) -> int:
    """Return the number of seats of a package (0 = no limit)."""
    from app.utils.subscription import get_tier

    return int(get_tier(str(subscription.plan_id), db).get("max_seats") or 0)


def free_seat_missing(db: Session, tribe_id: str, invitee_id: str) -> int | None:
    """Return the seat limit when *invitee_id* would not fit any more, else ``None``.

    The row is locked until the caller commits, so two invitations sent at once cannot both take the last seat.
    """
    if not tribe_billing_enabled():
        return None
    subscription = (
        db.query(TribeSubscription).filter(TribeSubscription.tribe_id == tribe_id).with_for_update().one_or_none()
    )
    if subscription is None:
        return None
    limit = max_seats(db, subscription)
    is_member = (
        db.query(TribeMembership.id)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id == invitee_id)
        .first()
    )
    if not limit or is_member is not None or seats_used(db, tribe_id, without_invitee=invitee_id) < limit:
        return None
    return limit


# ---------------------------------------------------------------------------
# Fair use
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FairUse:
    """Documents of a Tribe over the last months, compared with the fair-use number of its package."""

    limit: int
    """Documents per month in the package, 0 = no limit."""
    months: tuple[int, ...]
    """Documents per 30 days, newest first."""

    @property
    def average(self) -> float:
        """Average documents per month."""
        return sum(self.months) / len(self.months)

    def _above(self, share: float) -> bool:
        # One busy month (a drawer full of old paper) never counts, however large it was.
        busy_months = sum(count > self.limit for count in self.months)
        return bool(self.limit) and busy_months > 1 and self.average >= self.limit * share

    @property
    def above_limit(self) -> bool:
        """Whether the Tribe admins get a note."""
        return self._above(NOTE_AT)

    @property
    def paused(self) -> bool:
        """Whether new uploads wait."""
        return self._above(PAUSE_AT)


def fair_use(db: Session, subscription: TribeSubscription, now: datetime | None = None) -> FairUse:
    """Count the documents of all members together. Accounts the operator freed from the limit do not count."""
    end = now or datetime.now(timezone.utc)
    unlimited = select(UserProfile.user_id).where(UserProfile.allow_overage.is_(True))
    months = []
    for index in range(settings.fair_use_months):
        count = (
            db.query(func.count(FileRecord.id))
            .filter(
                FileRecord.billing_tribe_id == subscription.tribe_id,
                FileRecord.is_duplicate.is_(False),
                FileRecord.owner_id.not_in(unlimited),
                FileRecord.created_at > end - WINDOW * (index + 1),
                FileRecord.created_at <= end - WINDOW * index,
            )
            .scalar()
        )
        months.append(int(count or 0))
    return FairUse(limit=_document_limit(db, subscription), months=tuple(months))


def closed_reason(
    owner_id: str | None, source_integration_id: int | None = None, db: Session | None = None
) -> str | None:
    """Return why new documents of *owner_id* are not taken in after the end of the plan (#1504), else ``None``.

    For intake that has no quota check of its own: mailboxes, watch folders, links and bank statements. What waits
    there stays where it is, so nothing is lost and it comes in once the Tribe has a plan again.
    """
    if not owner_id or not tribe_billing_enabled():
        return None
    if db is None:
        from app.database import SessionLocal

        with SessionLocal() as own:
            return closed_reason(owner_id, source_integration_id, own)
    from app.utils.i18n import translate

    subscription = billing_subscription(db, owner_id, source_integration_id)
    if subscription is None or subscription.status != ENDED or subscription.free_of_charge:
        return None
    locale = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).scalar()
    return translate("tribe_plan.upload_ended", locale)


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------


def set_status(subscription: TribeSubscription, status: str, now: datetime | None = None) -> None:
    """Move a package to another state. Every state starts its own series of reminders. The caller commits."""
    if subscription.status == status:
        return
    now = now or datetime.now(timezone.utc)
    subscription.status = status
    subscription.reminder_stage = 0
    subscription.ended_at = now if status == ENDED else None
    if status == ACTIVE:
        subscription.period_start = now


def offered_plan_ids(db: Session) -> list[str]:
    """Return the ids of the plans that are on offer."""
    from app.utils.subscription import get_all_tiers

    return [str(tier["id"]) for tier in get_all_tiers(db)]


def first_plan_id(offered: list[str]) -> str:
    """Return the plan a new account starts its trial with, out of the plans on offer."""
    return "solo" if "solo" in offered else offered[0]


def _trial_end(db: Session, plan_id: str) -> datetime:
    from app.utils.subscription import get_tier

    return datetime.now(timezone.utc) + timedelta(days=int(get_tier(plan_id, db).get("trial_days") or 0))


def start_trial(db: Session, tribe_id: str, plan_id: str, contact_id: str | None) -> TribeSubscription:
    """Give a Tribe without a package the trial of *plan_id*. The caller commits."""
    subscription = TribeSubscription(
        tribe_id=tribe_id,
        plan_id=plan_id,
        status=TRIAL,
        period_start=datetime.now(timezone.utc),
        trial_ends_at=_trial_end(db, plan_id),
        contact_id=contact_id,
    )
    db.add(subscription)
    db.flush()
    return subscription


def start_solo(db: Session, owner_id: str) -> TribeSubscription | None:
    """Start the trial of a new account in its personal Tribe, the "Solo" Tribe. The caller commits."""
    if not tribe_billing_enabled():
        return None
    _tenant_id, tribe_id = ensure_personal_scope(db, owner_id)
    existing = get_subscription(db, tribe_id)
    if existing is not None:
        return existing
    package = start_trial(db, tribe_id, first_plan_id(offered_plan_ids(db)), owner_id)
    from app.services import referrals  # imports this module

    if referrals.was_recommended(db, owner_id):
        referrals.lengthen_trial(package)
    return package


def move_solo_package(db: Session, owner_id: str, tribe_id: str) -> None:
    """Take the package of a person's Solo Tribe along into the Tribe they just founded. The caller commits.

    The trial keeps its end date, so founding a Tribe does not start a second one. A trial grows to the first plan
    with more than one seat; a paid package stays what it is until the admin changes it.
    """
    if not tribe_billing_enabled() or get_subscription(db, tribe_id) is not None:
        return
    solo = get_subscription(db, personal_tribe_id(owner_id))
    if solo is None:
        return
    from app.utils.subscription import get_all_tiers

    plan_id = str(solo.plan_id)
    if solo.status == TRIAL and max_seats(db, solo) == 1:
        plan_id = next((str(tier["id"]) for tier in get_all_tiers(db) if tier.get("max_seats", 1) > 1), plan_id)
    # The documents of the last months move along, so the count does not start again either.
    db.query(FileRecord).filter(FileRecord.billing_tribe_id == solo.tribe_id).update(
        {FileRecord.billing_tribe_id: tribe_id}, synchronize_session=False
    )
    solo.tribe_id = tribe_id
    solo.plan_id = plan_id
    db.flush()


def take_package_back(db: Session, owner_id: str, tribe_id: str) -> None:
    """Undo :func:`move_solo_package` for a Tribe its founder gives up again. The caller commits.

    The trial keeps its end date and shrinks to the plan a new account starts with.
    """
    package = get_subscription(db, tribe_id)
    if package is None:
        return
    _tenant_id, personal = ensure_personal_scope(db, owner_id)
    if get_subscription(db, personal) is not None:
        return
    if package.status == TRIAL:
        package.plan_id = first_plan_id(offered_plan_ids(db))
    db.query(FileRecord).filter(FileRecord.billing_tribe_id == tribe_id).update(
        {FileRecord.billing_tribe_id: personal}, synchronize_session=False
    )
    package.tribe_id = personal
    db.flush()


def change_plan(db: Session, subscription: TribeSubscription, plan_id: str) -> None:
    """Switch the plan while nothing is paid yet. The caller commits.

    Raises:
        PlanChangeError: The plan is not on offer, has too few seats, or the change has to go through the payment.
    """
    if subscription.free_of_charge:
        raise PlanChangeError("error_free_of_charge")
    if subscription.status != TRIAL or subscription.stripe_subscription_id:
        raise PlanChangeError("error_paid")
    if plan_id not in offered_plan_ids(db):
        raise PlanChangeError("error_unknown_plan")
    check_seats_fit(db, str(subscription.tribe_id), plan_id)
    subscription.plan_id = plan_id


def set_by_operator(db: Session, tribe_id: str, plan_id: str, free_of_charge: bool) -> TribeSubscription:
    """Set the plan of a Tribe that does not pay through Stripe. The caller commits.

    A Tribe that is free of charge has no end date. Taking that back starts a trial, so nobody is cut off at once.
    """
    subscription = get_subscription(db, tribe_id)
    if subscription is None:
        subscription = start_trial(db, tribe_id, plan_id, None)
    elif subscription.free_of_charge and not free_of_charge:
        subscription.trial_ends_at = _trial_end(db, plan_id)
        set_status(subscription, TRIAL)
    subscription.plan_id = plan_id
    subscription.free_of_charge = free_of_charge
    if free_of_charge:
        subscription.trial_ends_at = None
        set_status(subscription, ACTIVE)
    return subscription


def check_seats_fit(db: Session, tribe_id: str, plan_id: str) -> None:
    """Raise :class:`PlanChangeError` when a plan has fewer seats than the Tribe uses."""
    from app.utils.subscription import get_tier

    seats = int(get_tier(plan_id, db).get("max_seats") or 0)
    if seats and seats_used(db, tribe_id) > seats:
        raise PlanChangeError("error_seats")


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def describe(db: Session, subscription: TribeSubscription) -> dict[str, Any]:
    """Return a package for the Tribe's own members. No payment ids and no costs."""
    from app.utils.subscription import get_tier

    use = fair_use(db, subscription)
    tier = get_tier(str(subscription.plan_id), db)
    return {
        "tribe_id": subscription.tribe_id,
        "plan_id": subscription.plan_id,
        "plan_name": tier["name"],
        "status": subscription.status,
        "billing_cycle": subscription.billing_cycle,
        "trial_ends_at": subscription.trial_ends_at.isoformat() if subscription.trial_ends_at else None,
        "free_of_charge": bool(subscription.free_of_charge),
        "paid": bool(subscription.stripe_subscription_id),
        "seats": {"used": seats_used(db, str(subscription.tribe_id)), "max": int(tier.get("max_seats") or 0)},
        "documents": {
            "limit": use.limit,
            "last_30_days": use.months[0],
            "average": round(use.average, 1),
            "months": len(use.months),
            "above_limit": use.above_limit,
            "paused": use.paused,
        },
    }


def notify_admins(
    db: Session, tribe_id: str, key: str, *, mail: bool = False, only: str | None = None, **values: Any
) -> None:
    """Send every admin of a Tribe (or *only* one) an in-app note in their language, and with *mail* an e-mail."""
    from app.utils.i18n import translate
    from app.utils.tribe_inbox import admins
    from app.utils.user_notification import EVENT_TRIBE_PLAN, create_in_app_notification

    tribe = db.get(Tribe, tribe_id)
    if tribe is None:
        return
    for owner_id in [person for person in admins(db, tribe_id) if only in (None, person)]:
        profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
        locale = str(profile.preferred_language or "en") if profile is not None else "en"
        values["tribe"] = tribe_display_name(tribe, owner_id, locale)
        title = translate(f"tribe_plan.{key}_title", locale, **values)
        body = translate(f"tribe_plan.{key}_body", locale, **values)
        create_in_app_notification(owner_id=owner_id, event_type=EVENT_TRIBE_PLAN, title=title, message=body)
        address = next((a for a in (profile.contact_email if profile else None, owner_id) if a and "@" in a), None)
        if mail and address and settings.email_host:
            try:
                send_plan_mail(address, title, body, translate("tribe_plan.mail_button", locale), locale)
            except Exception:  # noqa: BLE001 - the note in the app is there, and the next admin still gets a mail
                logger.warning("Could not send a mail about the plan of Tribe %s", tribe_id)


def send_fair_use_notes(db: Session) -> int:
    """Tell the admins once when their Tribe is above its fair-use number. Safe to repeat. Returns the notes sent."""
    if not tribe_billing_enabled():
        return 0
    sent = 0
    for subscription in db.query(TribeSubscription).filter(TribeSubscription.status != ENDED).all():
        use = fair_use(db, subscription)
        if not use.above_limit:
            subscription.fair_use_noticed_at = None
        elif subscription.fair_use_noticed_at is None:
            subscription.fair_use_noticed_at = datetime.now(timezone.utc)
            db.commit()  # marked first: a note that is missing is better than one that repeats every day
            notify_admins(db, str(subscription.tribe_id), "fair_use", average=round(use.average), limit=use.limit)
            sent += 1
        db.commit()
    return sent
