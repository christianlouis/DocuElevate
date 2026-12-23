"""End the Stripe payments of an account that is being deleted (#1845).

Stripe goes on charging until it is told to stop, so this runs before anything is deleted. When Stripe cannot be
reached or refuses, :class:`SubscriptionNotEnded` is raised and the account stays as it is.
"""

from __future__ import annotations

import logging
from typing import Any

import stripe
from sqlalchemy.orm import Session

from app.models import LocalUser, TribeMembership, TribeSubscription, UserProfile
from app.utils import tribe_subscriptions

logger = logging.getLogger(__name__)

#: Stripe states that never charge again and cannot be cancelled once more.
_OVER = ("canceled", "incomplete_expired")


class SubscriptionNotEnded(RuntimeError):
    """Stripe did not confirm the end of a subscription, so the account must not be deleted now."""

    def __init__(self) -> None:
        super().__init__("the subscription could not be ended at the payment provider; nothing was deleted")


def _end(client: stripe.StripeClient, customer_id: str | None, subscription_id: str | None) -> None:
    """Cancel everything Stripe could still charge this customer for, at once and without a refund."""
    running: dict[str, Any] = {}
    if customer_id:
        # An open checkout page first: paid later, it would start a new subscription nobody can end any more.
        for page in client.checkout.sessions.list(
            params={"customer": customer_id, "status": "open"}
        ).auto_paging_iter():
            client.checkout.sessions.expire(page.id)
        found = client.subscriptions.list(params={"customer": customer_id}).auto_paging_iter()
        running = {row.id: row for row in found}
    if subscription_id and subscription_id not in running:
        running[subscription_id] = client.subscriptions.retrieve(subscription_id)
    for row in running.values():
        if row.status not in _OVER:
            client.subscriptions.cancel(row.id)
            logger.info("Cancelled Stripe subscription %s of a deleted account", row.id)


def _other_admins(db: Session, tribe_id: str, owner_id: str) -> list[str]:
    """Return the other admins whose account still exists. Deleting a user leaves the membership row behind."""
    from app.utils.tribe_inbox import admins

    def exists(person: str) -> bool:
        return (
            db.query(UserProfile.id).filter(UserProfile.user_id == person).first() is not None
            or db.query(LocalUser.id).filter(LocalUser.email == person).first() is not None
        )

    return [person for person in admins(db, tribe_id) if person != owner_id and exists(person)]


def _hand_over(client: stripe.StripeClient, db: Session, package: TribeSubscription, person: str) -> None:
    """Make another Tribe admin the billing contact, also for the mails that Stripe sends."""
    if package.stripe_customer_id:
        contact_email = db.query(UserProfile.contact_email).filter(UserProfile.user_id == person).scalar()
        address = next((value for value in (contact_email, person) if value and "@" in value), "")
        client.customers.update(str(package.stripe_customer_id), params={"email": address})
    package.contact_id = person


def end_own_subscription(db: Session, owner_id: str) -> None:
    """End the subscription a person pays for their own account. Does nothing without a Stripe key.

    Raises:
        SubscriptionNotEnded: Stripe did not confirm it.
    """
    from app.api.billing import _get_stripe

    client = _get_stripe()
    profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
    if client is None or profile is None or not profile.stripe_customer_id:
        return
    try:
        _end(client, str(profile.stripe_customer_id), None)
    except stripe.StripeError as exc:
        logger.error("Stripe did not end the subscription of an account to delete: %s", type(exc).__name__)
        raise SubscriptionNotEnded from exc


def end_payments(db: Session, owner_id: str) -> list[tuple[str, str]]:
    """End what *owner_id* pays for, and hand the packages of Tribes with another admin over to that admin.

    Does nothing without a Stripe key. Safe to repeat. The caller commits and then calls :func:`tell_new_contacts`.

    Returns:
        Tribe id and new billing contact of every paid package that goes on.

    Raises:
        SubscriptionNotEnded: Stripe did not confirm it.
    """
    from app.api.billing import _get_stripe

    client = _get_stripe()
    if client is None:
        return []
    administered = db.query(TribeMembership.tribe_id).filter(
        TribeMembership.user_id == owner_id, TribeMembership.role == "admin"
    )
    packages = (
        db.query(TribeSubscription)
        .filter(TribeSubscription.tribe_id.in_(administered) | (TribeSubscription.contact_id == owner_id))
        .order_by(TribeSubscription.tribe_id)
        .all()
    )
    handed_over = []
    try:
        for package in packages:
            others = _other_admins(db, str(package.tribe_id), owner_id)
            if others:
                if package.contact_id in (owner_id, None):
                    _hand_over(client, db, package, others[0])
                    if package.stripe_subscription_id:
                        handed_over.append((str(package.tribe_id), others[0]))
                continue
            if package.stripe_customer_id or package.stripe_subscription_id:
                _end(client, package.stripe_customer_id, package.stripe_subscription_id)
            if package.stripe_subscription_id:
                package.stripe_subscription_id = None
                tribe_subscriptions.set_status(package, tribe_subscriptions.ENDED)
    except stripe.StripeError as exc:
        logger.error("Stripe did not end the payments of an account to delete: %s", type(exc).__name__)
        raise SubscriptionNotEnded from exc
    end_own_subscription(db, owner_id)
    return handed_over


def tell_new_contacts(db: Session, handed_over: list[tuple[str, str]]) -> None:
    """Tell the new billing contacts that the plan goes on and whose payment method is stored. Never raises."""
    for tribe_id, person in handed_over:
        try:
            tribe_subscriptions.notify_admins(db, tribe_id, "new_contact", mail=True, only=person)
        except Exception:  # noqa: BLE001 - a missing note must not stop the deletion
            logger.exception("Could not tell the new billing contact of Tribe %s", tribe_id)
