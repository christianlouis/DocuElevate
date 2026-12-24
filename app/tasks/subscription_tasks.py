"""Celery task to apply pending subscription changes that have become due.

Runs daily to ensure that scheduled downgrades are applied on time.
"""

import logging

from app.celery_app import celery

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.subscription_tasks.apply_pending_subscription_changes_all")
def apply_pending_subscription_changes_all() -> dict[str, int]:
    """Apply all pending subscription changes whose effective date has arrived.

    Iterates over every ``UserProfile`` that has a pending change and calls
    :func:`app.utils.subscription.apply_pending_subscription_changes` for
    each one.

    Returns:
        A dict with ``{"applied": <count>, "checked": <count>}``.
    """
    from app.database import SessionLocal
    from app.models import UserProfile
    from app.utils.subscription import apply_pending_subscription_changes

    applied = 0
    checked = 0
    db = SessionLocal()
    try:
        profiles = (
            db.query(UserProfile)
            .filter(
                UserProfile.subscription_change_pending_tier.isnot(None),
                UserProfile.subscription_change_pending_date.isnot(None),
            )
            .all()
        )
        for profile in profiles:
            checked += 1
            if apply_pending_subscription_changes(db, profile.user_id):
                applied += 1
    except Exception as exc:
        logger.error("Error in apply_pending_subscription_changes_all: %s", exc)
    finally:
        db.close()

    logger.info("apply_pending_subscription_changes_all: checked=%d applied=%d", checked, applied)
    return {"checked": checked, "applied": applied}


@celery.task(name="app.tasks.subscription_tasks.send_tribe_fair_use_notes", soft_time_limit=240, time_limit=300)
def send_tribe_fair_use_notes() -> int:
    """Tell Tribe admins once when their Tribe is above its fair-use number (#1503). Returns the notes sent."""
    from app.database import SessionLocal
    from app.utils.tribe_subscriptions import send_fair_use_notes

    with SessionLocal() as db:
        sent = send_fair_use_notes(db)
    logger.info("Fair-use notes: %d Tribe(s)", sent)
    return sent


@celery.task(name="app.tasks.subscription_tasks.advance_tribe_trials", soft_time_limit=240, time_limit=300)
def advance_tribe_trials() -> dict[str, int]:
    """Send trial reminders and end trials that ran out (#1504). Idempotent."""
    from app.database import SessionLocal
    from app.utils.tribe_trial import run_daily

    with SessionLocal() as db:
        result = run_daily(db)
    logger.info("Tribe trials: %d reminder(s), %d ended", result["reminded"], result["ended"])
    return result


@celery.task(name="app.tasks.subscription_tasks.give_referral_months", soft_time_limit=240, time_limit=300)
def give_referral_months() -> dict[str, int]:
    """Give the free months for recommendations that are due. Idempotent."""
    from app.database import SessionLocal
    from app.services.referrals import give_months

    with SessionLocal() as db:
        result = give_months(db)
    logger.info("Free months: %(given)d given, %(waiting)d waiting, %(void)d without a subscription", result)
    return result
