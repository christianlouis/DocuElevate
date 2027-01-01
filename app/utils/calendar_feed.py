"""Calendar subscription for due dates (#1526).

The feed is an iCalendar file (RFC 5545) of the owner's open facts that have a date.  Calendar apps cannot log in, so
the secret in the URL is the only authentication.  Only its hash is stored.  The feed holds no document text, no IBAN
and no file name: label, amount, correspondent, a link to the document page (which needs a login) and a link that marks
this one date done without a login (#1589, see :mod:`app.utils.calendar_answers`).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import secrets
from urllib.parse import quote

from sqlalchemy.orm import Session

from app.config import settings
from app.models import CalendarFeedToken, DocumentFact, FileRecord
from app.utils.calendar_answers import answer_label_key, answer_url
from app.utils.i18n import translate
from app.utils.notification_plan import language_of
from app.utils.upcoming import _correspondent

logger = logging.getLogger(__name__)

MAX_LINE_OCTETS = 75


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest under which a token is stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token(db: Session, owner_id: str) -> str:
    """Create a new secret for the owner, replacing the old one, and return it (shown once)."""
    token = secrets.token_urlsafe(32)
    row = db.query(CalendarFeedToken).filter(CalendarFeedToken.owner_id == owner_id).first()
    if row is None:
        row = CalendarFeedToken(owner_id=owner_id, token_hash=hash_token(token))
        db.add(row)
    else:
        row.token_hash = hash_token(token)
        row.created_at = dt.datetime.now(dt.timezone.utc)
    db.commit()
    return token


def revoke_token(db: Session, owner_id: str) -> bool:
    """Switch the feed off; return whether there was a link."""
    count = db.query(CalendarFeedToken).filter(CalendarFeedToken.owner_id == owner_id).delete()
    db.commit()
    return bool(count)


def feed_enabled(db: Session, owner_id: str) -> bool:
    """Return whether the owner has a subscription link."""
    return db.query(CalendarFeedToken.id).filter(CalendarFeedToken.owner_id == owner_id).first() is not None


def owner_for_token(db: Session, token: str) -> str | None:
    """Return the owner a token belongs to, or ``None``."""
    if not token or len(token) > 128:
        return None
    digest = hash_token(token)
    row = db.query(CalendarFeedToken).filter(CalendarFeedToken.token_hash == digest).first()
    if row is None or not hmac.compare_digest(row.token_hash, digest):
        return None
    return str(row.owner_id)


def escape_text(value: str) -> str:
    """Escape a TEXT value (RFC 5545 section 3.3.11)."""
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return value.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


def fold_line(line: str) -> str:
    """Fold a content line at 75 octets without splitting a UTF-8 character (section 3.1)."""
    out: list[str] = []
    current = ""
    size = 0
    limit = MAX_LINE_OCTETS
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > limit:
            out.append(current)
            current, size, limit = " ", 1, MAX_LINE_OCTETS
        current += char
        size += width
    out.append(current)
    return "\r\n".join(out)


def _amount(fact: DocumentFact) -> str:
    if fact.amount_cents is None:
        return ""
    return f"{fact.amount_cents / 100:.2f} {fact.currency or ''}".strip()


def _event(
    fact: DocumentFact, record: FileRecord, base_url: str, stamp: str, answer: tuple[CalendarFeedToken, str] | None
) -> list[str]:
    due = fact.due_date
    if due is None:
        return []
    summary = fact.label if not fact.amount_cents else f"{fact.label}: {_amount(fact)}"
    lines = [
        "BEGIN:VEVENT",
        f"UID:fact-{fact.id}@docuelevate",
        f"DTSTAMP:{stamp}",
        f"DTSTART;VALUE=DATE:{due:%Y%m%d}",
        f"DTEND;VALUE=DATE:{due + dt.timedelta(days=1):%Y%m%d}",
        f"SUMMARY:{escape_text(summary)}",
    ]
    description = []
    correspondent = _correspondent(record)
    if correspondent:
        description.append(correspondent)
    if answer is not None:
        feed, locale = answer
        description.append(f"{translate(answer_label_key(fact), locale)}: {answer_url(feed, fact, base_url)}")
    description.append(f"{base_url}/files/{record.id}")
    lines.append(f"DESCRIPTION:{escape_text(chr(10).join(description))}")
    lines.append(f"URL:{base_url}/files/{record.id}")
    if fact.updated_at:
        lines.append(f"LAST-MODIFIED:{fact.updated_at.astimezone(dt.timezone.utc):%Y%m%dT%H%M%SZ}")
    lines.append("TRANSP:TRANSPARENT")
    lines.append("END:VEVENT")
    return lines


def build_ics(db: Session, owner_id: str, base_url: str, now: dt.datetime | None = None) -> str:
    """Return the feed of the owner's open, dated facts on the owner's own documents."""
    from app.services.payment_reminders import replaced_payments
    from app.services.same_tasks import repeated

    now = now or dt.datetime.now(dt.timezone.utc)
    stamp = f"{now:%Y%m%dT%H%M%SZ}"
    base_url = base_url.rstrip("/")
    query = (
        db.query(DocumentFact, FileRecord)
        .join(FileRecord, DocumentFact.file_id == FileRecord.id)
        .filter(DocumentFact.status == "open", DocumentFact.due_date.isnot(None))
    )
    replaced = replaced_payments(db, owner_id=owner_id if settings.multi_user_enabled else None)
    if replaced:
        query = query.filter(DocumentFact.id.notin_(replaced))
    if settings.multi_user_enabled:
        query = query.filter(FileRecord.owner_id == owner_id)
    query = query.filter(DocumentFact.id.notin_(repeated(db, query)))  # one entry per task, not per letter
    rows = query.order_by(DocumentFact.due_date, DocumentFact.id).limit(1000).all()
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//DocuElevate//Due dates//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:DocuElevate",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
    ]
    feed = db.query(CalendarFeedToken).filter(CalendarFeedToken.owner_id == owner_id).first()
    answer = (feed, language_of(db, owner_id)) if feed is not None else None
    for fact, record in rows:
        lines.extend(_event(fact, record, base_url, stamp, answer))
    from app.services import own_dates
    from app.utils.receipt_session import calendar_lines

    lines.extend(calendar_lines(db, owner_id, base_url, stamp, now.date()))  # monthly receipts session (#1620)
    lines.extend(own_dates.calendar_lines(db, owner_id, base_url, stamp, now.date()))  # dates without a letter (#2139)
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold_line(line) for line in lines) + "\r\n"


def feed_url(base_url: str, token: str) -> str:
    """Return the subscription URL for a token."""
    return f"{base_url.rstrip('/')}/calendar/{quote(token, safe='')}.ics"
