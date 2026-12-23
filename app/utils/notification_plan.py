"""When and how a person hears about open questions: daily mail, push and quiet hours (#1587).

One :class:`~app.models.NotificationPlan` per person; no row means the defaults (mail at 07:00, push on, no quiet
hours). Hours are local hours of the instance time zone (``REMINDER_TIME_ZONE``).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import LocalUser, NotificationPlan, TribeMembership, UserProfile
from app.services.account_deletion import deletion_blocked
from app.utils.i18n import DEFAULT_LANGUAGE, SUPPORTED_LANGUAGE_CODES

logger = logging.getLogger(__name__)

DEFAULT_HOUR = 7


def plan_of(db: Session, owner_id: str) -> NotificationPlan:
    """Return the person's plan, or an unsaved one with the defaults."""
    plan = db.query(NotificationPlan).filter(NotificationPlan.owner_id == owner_id).first()
    return plan or NotificationPlan(
        owner_id=owner_id, digest_enabled=True, digest_hour=DEFAULT_HOUR, push_enabled=True, last_round_at=None
    )


def stored_plan(db: Session, owner_id: str) -> NotificationPlan:
    """Return the person's plan and create it when there is none; commits."""
    plan = plan_of(db, owner_id)
    if plan.id is not None:
        return plan
    db.add(plan)
    try:
        db.commit()
    except IntegrityError:  # created at the same moment
        db.rollback()
        return plan_of(db, owner_id)
    return plan


def is_quiet(plan: NotificationPlan, hour: int) -> bool:
    """Whether *hour* lies in the quiet hours; they may run over midnight."""
    start, end = plan.quiet_from, plan.quiet_to
    if start is None or end is None or start == end:
        return False
    return start <= hour < end if start < end else hour >= start or hour < end


def round_hour(plan: NotificationPlan) -> int:
    """The hour of the daily round: the chosen one, or the end of the quiet hours when it lies in them."""
    hour = int(plan.digest_hour)
    return int(plan.quiet_to or 0) if is_quiet(plan, hour) else hour


def may_push(db: Session, owner_id: str, now: dt.datetime | None = None) -> bool:
    """Whether a push may go to this person right now."""
    from app.utils.fact_reminders import instance_now

    plan = plan_of(db, owner_id)
    return bool(plan.push_enabled) and not is_quiet(plan, instance_now(now).hour)


def mail_address(db: Session, owner_id: str) -> str | None:
    """Where mails to this person go: the address of the profile, of the local account, or the account name itself."""
    contact = db.query(UserProfile.contact_email).filter(UserProfile.user_id == owner_id).scalar()
    if not contact:
        contact = (
            db.query(LocalUser.email)
            .filter(LocalUser.is_active.is_(True), (LocalUser.username == owner_id) | (LocalUser.email == owner_id))
            .limit(1)
            .scalar()
        )
    address = str(contact or owner_id).strip()
    return address if "@" in address and not any(c.isspace() for c in address) else None


def is_reachable(db: Session, owner_id: str) -> bool:
    """Whether the account is neither blocked nor being deleted."""
    blocked = db.query(UserProfile.id).filter(UserProfile.user_id == owner_id, UserProfile.is_blocked.is_(True)).first()
    return blocked is None and not deletion_blocked(db, owner_id)


def digest_address(db: Session, plan: NotificationPlan) -> str | None:
    """Return where the daily mail goes, or ``None`` when this person gets none."""
    if not plan.digest_enabled or not settings.email_host:
        return None
    return mail_address(db, str(plan.owner_id))


def language_of(db: Session, owner_id: str) -> str:
    """Return the language for messages: chosen, last seen, that of an admin of the person's Tribe, or the default."""
    candidates = [_own_language(db, owner_id)]
    if candidates[0] is None:
        tribes = db.query(TribeMembership.tribe_id).filter(TribeMembership.user_id == owner_id)
        admins = (
            db.query(TribeMembership.user_id)
            .filter(TribeMembership.tribe_id.in_(tribes), TribeMembership.role == "admin")
            .order_by(TribeMembership.id)
            .limit(5)
        )
        candidates = [*(_own_language(db, row[0]) for row in admins), settings.default_document_language]
    return next((code for code in candidates if code in SUPPORTED_LANGUAGE_CODES), DEFAULT_LANGUAGE)


def _own_language(db: Session, owner_id: str) -> str | None:
    chosen = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).scalar()
    seen = db.query(NotificationPlan.seen_language).filter(NotificationPlan.owner_id == owner_id).scalar()
    return chosen or seen or None


def remember_language(db: Session, owner_id: str, locale: str) -> None:
    """Keep the language in which the person last used DocuElevate, for mails to people who never chose one."""
    if locale not in SUPPORTED_LANGUAGE_CODES:
        return
    plan = stored_plan(db, owner_id)
    if plan.seen_language != locale:
        plan.seen_language = locale
        db.commit()


# ---------------------------------------------------------------------------
# Switching the mail off from the mail itself, also for people who cannot sign in
# ---------------------------------------------------------------------------


def _stop_proof(plan_id: int) -> str:
    key = str(settings.session_secret or "").encode()
    return hmac.new(key, f"daily-mail-stop:{plan_id}".encode(), hashlib.sha256).hexdigest()


def stop_token(plan: NotificationPlan) -> str:
    """Return the secret of the link that switches this person's daily mail off, and does nothing else."""
    return f"{plan.id}-{_stop_proof(int(plan.id))}"


def plan_by_stop_token(db: Session, token: str) -> NotificationPlan | None:
    """Return the plan a stop link belongs to."""
    plan_id, _, proof = token.partition("-")
    if not (plan_id.isascii() and plan_id.isdigit()) or len(plan_id) > 9 or not settings.session_secret:
        return None
    if not hmac.compare_digest(_stop_proof(int(plan_id)).encode(), proof.encode()):
        return None
    return db.get(NotificationPlan, int(plan_id))
