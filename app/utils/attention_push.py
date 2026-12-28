"""Push notifications for documents that need the user: review and failed delivery.

Only for a question that is asked now, not for one that can wait (see
:mod:`app.utils.question_levels`).  At most one push per owner and event type every
15 minutes, so a stack scan that creates 30 review items sends one push. The text holds counts only, never a
filename, sender or any document content. The payload names the question, so that
the app opens it; if it is the only new one, the notification offers its answers
(#1588). Without Redis nothing is sent.
"""

import datetime as dt
import logging

import redis
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import UserNotificationPreference, UserProfile
from app.utils.attention_feed import is_only_new_item, open_item_for, push_category, push_data
from app.utils.attention_items import KIND_DELIVERY, KIND_REVIEW
from app.utils.i18n import translate
from app.utils.notification_plan import may_push
from app.utils.question_levels import LEVEL_WAIT, current_round, rank_questions
from app.utils.user_notification import EVENT_DELIVERY_FAILED, EVENT_NEEDS_REVIEW

logger = logging.getLogger(__name__)

PUSH_CHANNEL = "push"
WINDOW_SECONDS = 15 * 60
_LISTS = {EVENT_NEEDS_REVIEW: "review", EVENT_DELIVERY_FAILED: "delivery"}
_KINDS = {EVENT_NEEDS_REVIEW: KIND_REVIEW, EVENT_DELIVERY_FAILED: KIND_DELIVERY}

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    """Return a shared Redis client with short timeouts."""
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            settings.redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
        )
    return _client


def push_enabled(db: Session, owner_id: str, event_type: str) -> bool:
    """Push is on by default; a stored ``push`` preference with is_enabled false turns it off."""
    off = (
        db.query(UserNotificationPreference.id)
        .filter(
            UserNotificationPreference.owner_id == owner_id,
            UserNotificationPreference.event_type == event_type,
            UserNotificationPreference.channel_type == PUSH_CHANNEL,
            UserNotificationPreference.is_enabled.is_(False),
        )
        .first()
    )
    return off is None


def _claim_window(owner_id: str, event_type: str) -> bool:
    """True for the first event of a window. Fails closed when Redis is unreachable."""
    try:
        return bool(_redis().set(f"attention-push:{owner_id}:{event_type}", "1", nx=True, ex=WINDOW_SECONDS))
    except Exception:
        logger.warning("Attention push skipped: Redis unavailable", exc_info=True)
        return False


def _count(db: Session, owner_id: str, event_type: str) -> int:
    """Count the questions of this event in the owner's current round."""
    kind = _KINDS[event_type]
    return sum(bool(item.kind == kind and item.owner_id == owner_id) for item in current_round(db, owner_id))


def notify_attention(owner_id: str | None, event_type: str, file_id: int | None) -> bool:
    """Send one push for a document that needs the user. Never raises. Returns True when sent."""
    if not owner_id or event_type not in _LISTS:
        return False
    try:
        with SessionLocal() as db:
            if not push_enabled(db, owner_id, event_type):
                return False
            if not may_push(db, owner_id):
                return False  # the daily round tells what came in during the quiet hours
            item = open_item_for(db, owner_id, _KINDS[event_type], file_id)
            if item is not None and rank_questions(db, [item])[0].level == LEVEL_WAIT:
                return False
            if not _claim_window(owner_id, event_type):
                return False
            count = max(_count(db, owner_id, event_type), 1)
            data = {"event_type": event_type, "file_id": file_id, "list": _LISTS[event_type]}
            category = None
            if item is not None:
                data |= push_data(item)
                if is_only_new_item(db, item, dt.timedelta(seconds=WINDOW_SECONDS)):
                    category = push_category(db, item)
            profile = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).first()
        locale = profile[0] if profile else None
        kind = event_type.removeprefix("document.")
        suffix = "one" if count == 1 else "many"
        from app.utils.push_notification import send_push_to_owner

        send_push_to_owner(
            owner_id=owner_id,
            title=translate(f"push.{kind}_title", locale),
            body=translate(f"push.{kind}_{suffix}", locale, count=count),
            data=data,
            category_id=category,
        )
        return True
    except Exception:
        logger.exception("Attention push failed for event %s", event_type)
        return False
