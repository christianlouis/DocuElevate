"""Mark a date done from the calendar, without signing in (#1589).

Every event of the calendar feed (#1526) holds one link to the public answer page (#1586). Most dates have no open
question yet, and a feed is fetched many times a day, so these links are not stored: the secret is derived from the
feed's own secret hash and the date. Fetching again gives the same link, and a renewed or switched off feed ends all
of its links at once. A link does one thing: it marks this one date done, for as long as the date is open.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import re

from sqlalchemy.orm import Session

from app.config import settings
from app.models import CalendarFeedToken, DocumentFact, FileRecord, UserProfile
from app.services.account_deletion import deletion_blocked
from app.services.same_tasks import follow, twins
from app.utils.answer_links import CHANNEL, UNDO_HOURS

logger = logging.getLogger(__name__)

DONE = "done"
_TOKEN = re.compile(r"c(\d{1,9})-(\d{1,9})-([0-9a-f]{64})")


def is_calendar_token(token: str) -> bool:
    """Return whether *token* has the form of a calendar link; stored answer links never look like this."""
    return _TOKEN.fullmatch(token) is not None


def _secret(feed: CalendarFeedToken, fact_id: int) -> str:
    key = str(settings.session_secret or "").encode()
    message = f"calendar-answer:{feed.id}:{feed.token_hash}:{fact_id}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def answer_url(feed: CalendarFeedToken, fact: DocumentFact, base_url: str) -> str:
    """Return the address on which the feed's owner marks *fact* done; always the same for one feed."""
    return f"{base_url.rstrip('/')}/a/c{feed.id}-{fact.id}-{_secret(feed, int(fact.id))}"


def answer_label_key(fact: DocumentFact) -> str:
    """Return the translation key of the answer: payments are paid, everything else is done."""
    return "calendar_feed.answer_paid" if fact.kind == "payment_due" else "calendar_feed.answer_done"


def _find(db: Session, token: str) -> tuple[str, DocumentFact, FileRecord] | None:
    """Return who acts, the date and its document, when the link is genuine and the person may still act."""
    match = _TOKEN.fullmatch(token)
    if match is None:
        return None
    feed = db.get(CalendarFeedToken, int(match[1]))
    if feed is None or not hmac.compare_digest(_secret(feed, int(match[2])), match[3]):
        return None
    owner_id = str(feed.owner_id)
    blocked = db.query(UserProfile.id).filter(UserProfile.user_id == owner_id, UserProfile.is_blocked.is_(True)).first()
    if blocked or deletion_blocked(db, owner_id):
        return None
    row = (
        db.query(DocumentFact, FileRecord)
        .join(FileRecord, FileRecord.id == DocumentFact.file_id)
        .filter(DocumentFact.id == int(match[2]))
        .first()
    )
    if row is None or (settings.multi_user_enabled and row[1].owner_id != owner_id):
        return None
    return owner_id, row[0], row[1]


def open_fact(db: Session, token: str) -> tuple[str, DocumentFact, FileRecord] | None:
    """Return who acts, the date and its document while the date is open, else ``None``. Changes nothing."""
    found = _find(db, token)
    return found if found is not None and found[1].status == "open" else None


def mark_done(db: Session, token: str) -> tuple[str, DocumentFact, FileRecord] | None:
    """Mark the date behind *token* done and close its question; ``None`` when the link cannot be used. Commits."""
    from app.utils.attention_items import KIND_FACT_DUE, close_for_file
    from app.utils.upcoming import invalidate_upcoming_counts

    found = open_fact(db, token)
    if found is None:
        return None
    owner_id, fact, _record = found
    others, now = twins(db, fact), dt.datetime.now(dt.timezone.utc)
    claimed = (
        db.query(DocumentFact)
        .filter(DocumentFact.id == fact.id, DocumentFact.status == "open")
        .update({"status": "done", "resolved_at": now}, synchronize_session=False)
    )
    if claimed != 1:
        db.rollback()
        return None
    close_for_file(
        db, KIND_FACT_DUE, int(fact.file_id), actor=owner_id, channel=CHANNEL, match={"fact_id": int(fact.id)}
    )
    db.refresh(fact)
    follow(db, fact, others, owner_id, CHANNEL)
    db.commit()
    db.refresh(fact)
    invalidate_upcoming_counts(fact.owner_id)
    logger.info("Date %s marked done from the calendar", fact.id)
    return found


def undo(db: Session, token: str) -> tuple[str, DocumentFact, FileRecord] | None:
    """Open the date again within a day after it was marked done; ``None``: not possible. Commits.

    Its question is asked again by the daily check while the date is less than a week away.
    """
    from app.utils.upcoming import invalidate_upcoming_counts

    found = _find(db, token)
    if found is None:
        return None
    fact = found[1]
    if fact.status != "done" or fact.resolved_at is None:
        return None
    resolved = fact.resolved_at if fact.resolved_at.tzinfo else fact.resolved_at.replace(tzinfo=dt.timezone.utc)
    if resolved <= dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=UNDO_HOURS):
        return None
    others = twins(db, fact)
    fact.status = "open"
    fact.resolved_at = None
    follow(db, fact, others, found[0], CHANNEL)
    db.commit()
    invalidate_upcoming_counts(fact.owner_id)
    return found
