"""Emergency folder: documents a trusted person may open when it matters (#1543).

The owner picks the documents one by one and names up to :data:`MAX_CONTACTS` trusted people, who need no account.
Each gets a lasting link by mail. That link shows no document and can only *ask* for the folder. The owner is told at
once and can refuse with one click, without signing in. Only when the waiting period is over does the folder open: a
second link goes to the trusted person's mailbox and shows the documents for :data:`OPEN_DAYS` days.

Rules that keep it safe:

* The waiting period starts when the mail to the owner went out, not before. While the owner cannot be told, the folder
  stays closed.
* Every change of state is one conditional UPDATE, so a refusal and the end of the waiting period cannot both win.
* What the folder holds is checked again on every view: documents that were handed over, deleted, or raised to
  protection level E are no longer in it.
* Only hashes of both secrets are stored.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
import re
import secrets
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AttentionItem, EmergencyContact, EmergencyDocument, EmergencyFolder, FileRecord, UserProfile
from app.utils.answer_links import base_url, hash_token, issue_answer_link
from app.utils.attention_items import STATE_ANSWERED, STATE_EXPIRED, STATE_OBSOLETE, STATE_OPEN, produce_emergency
from app.utils.encryption import decrypt_value, encrypt_value
from app.utils.fact_reminders import instance_now
from app.utils.i18n import format_datetime, translate
from app.utils.notification_plan import is_reachable, language_of, mail_address
from app.utils.protection import LEVEL_E
from app.utils.user_scope import get_file_role

logger = logging.getLogger(__name__)

IDLE = "idle"
REQUESTED = "requested"
WAITING = "waiting"
OPEN = "open"
REFUSED = "refused"
#: A request is on its way and the owner can still refuse it.
WAITING_STATES = (REQUESTED, WAITING)

WAIT_CHOICES = (1, 3, 7, 14, 30)
DEFAULT_WAIT_DAYS = 7
OPEN_DAYS = 30
ASK_AGAIN_HOURS = 24
RESEND_MINUTES = 10
MAX_CONTACTS = 5
MAX_DOCUMENTS = 100
MAX_NOTE = 4000
MAX_NAME = 120

SINGLE_USER = "default"
EVENT = "emergency.folder"
_EMAIL = re.compile(r"[^\s@<>,;:\"()\[\]\\]{1,64}@[^\s@<>,;:\"()\[\]\\]+\.[^\s@<>,;:\"()\[\]\\.]{2,}")
_VERSIONS = 10


class EmergencyError(ValueError):
    """Something the owner has to change. ``str(exc)`` is the suffix of the key ``emergency.error_<code>``."""


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _utc(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


# ---------------------------------------------------------------------------
# The owner's side
# ---------------------------------------------------------------------------


def wait_days(db: Session, owner_id: str) -> int:
    """Return the waiting period of *owner_id* in days."""
    stored = db.query(EmergencyFolder.wait_days).filter(EmergencyFolder.owner_id == owner_id).scalar()
    return int(stored or DEFAULT_WAIT_DAYS)


def note(db: Session, owner_id: str) -> str:
    """Return the owner's note for the trusted people."""
    stored = db.query(EmergencyFolder.note).filter(EmergencyFolder.owner_id == owner_id).scalar()
    return (decrypt_value(stored) or "") if stored else ""


def save_settings(db: Session, owner_id: str, *, days: int, text: str) -> None:
    """Store waiting period and note; commits. A request that is already waiting keeps its date."""
    if days not in WAIT_CHOICES:
        raise EmergencyError("wait")
    row = db.query(EmergencyFolder).filter(EmergencyFolder.owner_id == owner_id).first()
    if row is None:
        row = EmergencyFolder(owner_id=owner_id)
        db.add(row)
    row.wait_days = days
    row.note = encrypt_value(text.strip()[:MAX_NOTE]) if text.strip() else None
    db.commit()


def can_tell_owner(db: Session, owner_id: str) -> bool:
    """Whether a request would reach the owner by mail. Without that the folder never opens."""
    return bool(settings.email_host and mail_address(db, owner_id))


def owner_name(db: Session, owner_id: str) -> str:
    """Return how the owner is called in mails to trusted people."""
    name = db.query(UserProfile.display_name).filter(UserProfile.user_id == owner_id).scalar()
    return " ".join(str(name or mail_address(db, owner_id) or "DocuElevate").split())[:MAX_NAME]


def refusal(record: FileRecord) -> str:
    """Return why a document cannot be in the folder: ``locked``, ``waiting`` or nothing."""
    if record.protection_level == LEVEL_E:
        return "locked"
    return "waiting" if record.assignment_pending else ""


def add_document(db: Session, owner_id: str, record: FileRecord) -> None:
    """Put *record* into the folder; commits. The caller checked that *owner_id* owns it."""
    if reason := refusal(record):
        raise EmergencyError(reason)
    rows = db.query(EmergencyDocument).filter(EmergencyDocument.owner_id == owner_id)
    if rows.filter(EmergencyDocument.file_id == record.id).first() is not None:
        return
    if rows.count() >= MAX_DOCUMENTS:
        raise EmergencyError("full")
    db.add(EmergencyDocument(owner_id=owner_id, file_id=record.id))
    try:
        db.commit()
    except IntegrityError:  # added at the same moment
        db.rollback()


def remove_document(db: Session, owner_id: str, file_id: int) -> bool:
    """Take a document out of the folder; commits."""
    removed = db.query(EmergencyDocument).filter_by(owner_id=owner_id, file_id=file_id).delete()
    db.commit()
    return bool(removed)


def _current(db: Session, record: FileRecord) -> FileRecord:
    """Follow a replaced scan to the complete one that took its place."""
    for _ in range(_VERSIONS):
        newer = db.get(FileRecord, record.superseded_by_id) if record.superseded_by_id else None
        if newer is None or newer.deleted_at is not None:
            break
        record = newer
    return record


def documents(db: Session, owner_id: str) -> list[tuple[int, FileRecord]]:
    """Return what the folder shows right now: the id it was added under, and the document."""
    rows = (
        db.query(EmergencyDocument.file_id, FileRecord)
        .join(FileRecord, FileRecord.id == EmergencyDocument.file_id)
        .filter(EmergencyDocument.owner_id == owner_id)
        .order_by(EmergencyDocument.id)
        .all()
    )
    found = []
    for file_id, stored in rows:
        record = _current(db, stored)
        if get_file_role(record, owner_id, db) == "owner" and not refusal(record):
            found.append((int(file_id), record))
    return found


def add_contact(db: Session, owner_id: str, name: str, email: str) -> EmergencyContact:
    """Name a trusted person and send them their link; commits only when the mail went out."""
    name, email = " ".join(name.split())[:MAX_NAME], email.strip().lower()
    if not name:
        raise EmergencyError("name")
    if len(email) > 320 or not _EMAIL.fullmatch(email):
        raise EmergencyError("email")
    if not can_tell_owner(db, owner_id):
        raise EmergencyError("mail_missing")
    if email == str(mail_address(db, owner_id)).lower():
        raise EmergencyError("own_email")
    others = db.query(EmergencyContact).filter(EmergencyContact.owner_id == owner_id)
    if others.filter(EmergencyContact.email == email).first() is not None:
        raise EmergencyError("known")
    if others.count() >= MAX_CONTACTS:
        raise EmergencyError("contacts_full")
    contact = EmergencyContact(owner_id=owner_id, name=name, email=email, status=IDLE, token_hash="")
    db.add(contact)
    send_invitation(db, contact)
    return contact


def send_invitation(db: Session, contact: EmergencyContact) -> None:
    """Send the lasting link, with a new secret; the former link stops working. Commits when the mail went out."""
    token = secrets.token_urlsafe(32)
    contact.token_hash = hash_token(token)
    try:
        db.flush()
        _mail_contact(db, contact, "invite", f"{base_url()}/emergency/{token}", days=wait_days(db, contact.owner_id))
    except IntegrityError:
        db.rollback()
        raise EmergencyError("known") from None
    except Exception as exc:
        db.rollback()
        logger.warning("Could not send the link of an emergency folder: %s", type(exc).__name__)
        raise EmergencyError("mail_failed") from exc
    db.commit()


def remove_contact(db: Session, contact: EmergencyContact, actor: str) -> None:
    """Remove a trusted person; both links stop working at once. Commits."""
    _close_question(db, contact, STATE_OBSOLETE, actor)
    db.delete(contact)
    db.commit()


# ---------------------------------------------------------------------------
# Changes of state. Each is claimed in one statement; the caller commits unless noted.
# ---------------------------------------------------------------------------


def _claim(db: Session, contact: EmergencyContact, from_states: tuple[str, ...], values: dict[str, Any]) -> bool:
    """Move *contact* on when it is still in one of *from_states*. Of two attempts only one wins."""
    claimed = (
        db.query(EmergencyContact)
        .filter(EmergencyContact.id == contact.id, EmergencyContact.status.in_(from_states))
        .update(values, synchronize_session=False)
    )
    db.refresh(contact)
    return claimed == 1


def _close_question(db: Session, contact: EmergencyContact, state: str, actor: str | None = None) -> None:
    from app.utils import attention_events

    item = db.get(AttentionItem, contact.attention_item_id) if contact.attention_item_id else None
    if item is None or item.state != STATE_OPEN:
        return
    item.state = state
    item.answered_by = actor
    item.answered_via = "web" if actor else None
    item.answered_at = _now()
    if state == STATE_ANSWERED:
        attention_events.announce_answered(db, item)


def may_ask(contact: EmergencyContact, now: dt.datetime | None = None) -> bool:
    """Whether the person can ask now. After a refusal they can again a day later: it may be serious by then."""
    if contact.status == REFUSED and contact.refused_at is not None:
        return _utc(contact.refused_at) + dt.timedelta(hours=ASK_AGAIN_HOURS) <= (now or _now())
    return contact.status == IDLE


def ask(db: Session, contact: EmergencyContact) -> bool:
    """Ask for the folder and tell the owner. Returns whether there is a new request; commits."""
    if not may_ask(contact):
        return False
    fresh = {
        "status": REQUESTED,
        "requested_at": _now(),
        **dict.fromkeys(("opens_at", "reminded_at", "opened_at", "closes_at", "access_sent_at", "viewed_at")),
        "access_hash": None,
        "refused_at": None,
        "attention_item_id": None,
    }
    if not _claim(db, contact, (IDLE, REFUSED), fresh):
        db.rollback()
        return False
    db.commit()
    tell_owner(db, contact)
    return True


def tell_owner(db: Session, contact: EmergencyContact) -> bool:
    """Tell the owner about a request and start the waiting period. Commits; without a sent mail nothing changes."""
    owner_id = str(contact.owner_id)
    if not is_reachable(db, owner_id) or not can_tell_owner(db, owner_id):
        return False
    opens_at = _now() + dt.timedelta(days=wait_days(db, owner_id))
    if not _claim(db, contact, (REQUESTED,), {"status": WAITING, "opens_at": opens_at}):
        db.rollback()
        return False
    try:
        item = produce_emergency(db, contact)
        contact.attention_item_id = item.id
        _mail_owner(db, contact, "request", refuse_url=issue_answer_link(db, item, owner_id, commit=False))
    except Exception as exc:  # noqa: BLE001 - stays "requested"; the next round tries again
        db.rollback()
        logger.error("Could not tell the owner about an emergency request: %s", type(exc).__name__)
        return False
    db.commit()
    _notify(db, contact, "request")
    return True


def refuse(db: Session, contact: EmergencyContact, *, from_states: tuple[str, ...]) -> bool:
    """Refuse a request, or close the folder again. The caller commits, then calls :func:`tell_refused`."""
    return _claim(
        db, contact, from_states, {"status": REFUSED, "refused_at": _now(), "access_hash": None, "closes_at": None}
    )


def refuse_on_page(db: Session, contact: EmergencyContact, actor: str) -> bool:
    """Refuse or close from the owner's page; commits."""
    if not refuse(db, contact, from_states=(*WAITING_STATES, OPEN)):
        db.rollback()
        return False
    _close_question(db, contact, STATE_ANSWERED, actor)
    db.commit()
    tell_refused(db, contact)
    return True


def tell_refused(db: Session, contact: EmergencyContact) -> None:
    """Tell the trusted person that the folder stays closed. A failed mail changes nothing: their page says it too."""
    try:
        _mail_contact(db, contact, "refused", None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not send the refusal of an emergency request: %s", type(exc).__name__)


def withdraw(db: Session, contact: EmergencyContact) -> bool:
    """The trusted person takes the request back; commits."""
    if not _claim(db, contact, WAITING_STATES, {"status": IDLE, "opens_at": None}):
        db.rollback()
        return False
    _close_question(db, contact, STATE_OBSOLETE)
    db.commit()
    return True


def open_folder(db: Session, contact: EmergencyContact, *, actor: str | None = None) -> bool:
    """Open the folder because the waiting period is over, or at once when the owner (*actor*) says so. Commits."""
    now = _now()
    values = {"status": OPEN, "opened_at": now, "closes_at": now + dt.timedelta(days=OPEN_DAYS)}
    if not _claim(db, contact, WAITING_STATES if actor else (WAITING,), values):
        db.rollback()
        return False
    _close_question(db, contact, STATE_ANSWERED if actor else STATE_EXPIRED, actor)
    db.commit()
    send_access(db, contact)
    if not actor:
        try:
            _mail_owner(db, contact, "opened")
        except Exception as exc:  # noqa: BLE001 - the owner was told before; the notification below remains
            logger.error("Could not mail the owner that the emergency folder is open: %s", type(exc).__name__)
        _notify(db, contact, "opened")
    return True


def send_access(db: Session, contact: EmergencyContact) -> bool:
    """Send the link that shows the documents, with a new secret. Commits when the mail went out."""
    token = secrets.token_urlsafe(32)
    if not _claim(db, contact, (OPEN,), {"access_hash": hash_token(token), "access_sent_at": _now()}):
        db.rollback()
        return False
    try:
        _mail_contact(db, contact, "access", f"{base_url()}/emergency/{token}")
    except Exception as exc:  # noqa: BLE001 - the next round tries again
        db.rollback()
        logger.error("Could not send the link to an open emergency folder: %s", type(exc).__name__)
        return False
    db.commit()
    return True


def may_resend(contact: EmergencyContact) -> bool:
    """Whether the link to the open folder can be sent again now."""
    sent = contact.access_sent_at
    return contact.status == OPEN and (sent is None or _utc(sent) + dt.timedelta(minutes=RESEND_MINUTES) <= _now())


# ---------------------------------------------------------------------------
# The links
# ---------------------------------------------------------------------------


def find(db: Session, token: str) -> tuple[EmergencyContact, bool] | None:
    """Return the trusted person behind *token* and whether this link shows the documents. ``None``: unusable."""
    if not token or len(token) > 128:
        return None
    digest = hash_token(token)
    contact = (
        db.query(EmergencyContact)
        .filter((EmergencyContact.token_hash == digest) | (EmergencyContact.access_hash == digest))
        .first()
    )
    if contact is None or not is_reachable(db, str(contact.owner_id)):
        return None
    if contact.access_hash != digest:
        return contact, False
    if contact.status != OPEN or contact.closes_at is None or _utc(contact.closes_at) <= _now():
        return None
    return contact, True


# ---------------------------------------------------------------------------
# The clock
# ---------------------------------------------------------------------------


def advance(db: Session) -> dict[str, int]:
    """Do what is due: tell owners, remind them a day before, open, send links again, close. Idempotent."""
    now = _now()
    counts = dict.fromkeys(("told", "reminded", "opened", "sent", "closed"), 0)

    def each(*conditions: Any) -> list[EmergencyContact]:
        ids = [row.id for row in db.query(EmergencyContact.id).filter(*conditions).order_by(EmergencyContact.id)]
        found = (db.get(EmergencyContact, one) for one in ids)
        return [one for one in found if one is not None and is_reachable(db, str(one.owner_id))]

    for contact in each(EmergencyContact.status == REQUESTED):
        counts["told"] += tell_owner(db, contact)
    soon = now + dt.timedelta(days=1)
    for contact in each(
        EmergencyContact.status == WAITING,
        EmergencyContact.reminded_at.is_(None),
        EmergencyContact.opens_at > now,
        EmergencyContact.opens_at <= soon,
        EmergencyContact.requested_at <= now - dt.timedelta(hours=12),  # not right after the first mail
    ):
        counts["reminded"] += _remind(db, contact)
    for contact in each(EmergencyContact.status == WAITING, EmergencyContact.opens_at <= now):
        counts["opened"] += open_folder(db, contact)
    for contact in each(EmergencyContact.status == OPEN, EmergencyContact.access_sent_at.is_(None)):
        counts["sent"] += send_access(db, contact)
    for contact in each(EmergencyContact.status == OPEN, EmergencyContact.closes_at <= now):
        if _claim(db, contact, (OPEN,), {"status": IDLE, "access_hash": None}):
            counts["closed"] += 1
        db.commit()
    return counts


def _remind(db: Session, contact: EmergencyContact) -> bool:
    item = db.get(AttentionItem, contact.attention_item_id) if contact.attention_item_id else None
    if item is None or not _claim(db, contact, (WAITING,), {"reminded_at": _now()}):
        db.rollback()
        return False
    try:
        url = issue_answer_link(db, item, str(contact.owner_id), commit=False)
        _mail_owner(db, contact, "reminder", refuse_url=url)
    except Exception as exc:  # noqa: BLE001 - the next round tries again
        db.rollback()
        logger.error("Could not remind the owner of an emergency request: %s", type(exc).__name__)
        return False
    db.commit()
    _notify(db, contact, "reminder")
    return True


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def when(value: dt.datetime | None, locale: str) -> str:
    """Return a moment in the instance's time zone and in the way the language writes it."""
    return format_datetime(instance_now(_utc(value)), locale) if value else ""


def _values(db: Session, contact: EmergencyContact, locale: str, **extra: Any) -> dict[str, str]:
    values = {
        "name": contact.name,
        "owner": owner_name(db, str(contact.owner_id)),
        "date": when(contact.opens_at, locale),
        "until": when(contact.closes_at, locale),
        "open_days": OPEN_DAYS,
        **extra,
    }
    return {key: str(value) for key, value in values.items()}


def _send(
    address: str, kind: str, locale: str, values: dict[str, str], links: list[tuple[str, str]], reply_to: str | None
) -> None:
    """Send one mail: ``emergency_mail.<kind>_subject`` and ``_text``, one button per link."""
    from app.utils.local_auth import _mail_button, _mail_html, _paragraph, _smtp_send

    def t(suffix: str, params: dict[str, str]) -> str:
        return translate(f"emergency_mail.{kind}_{suffix}", locale, **params)

    escaped = {key: html.escape(value) for key, value in values.items()}
    buttons = [(translate(f"emergency_mail.{label}", locale), url) for label, url in links]
    content = "".join(_paragraph(part) for part in t("text", escaped).split("\n\n"))
    content += "".join(_mail_button(html.escape(url, quote=True), html.escape(label)) for label, url in buttons)
    body = _mail_html(art="space", lang=locale, heading=t("subject", escaped), content=content)
    plain = "\n\n".join([t("text", values), *(f"{label}: {url}" for label, url in buttons)])
    _smtp_send(t("subject", values), body, plain, address, art="space", reply_to=reply_to)


def _mail_contact(db: Session, contact: EmergencyContact, kind: str, url: str | None, **extra: Any) -> None:
    owner_id = str(contact.owner_id)
    locale = language_of(db, owner_id)
    links = [(f"{kind}_button", url)] if url else []
    values = _values(db, contact, locale, **extra)
    _send(str(contact.email), kind, locale, values, links, mail_address(db, owner_id))


def _mail_owner(db: Session, contact: EmergencyContact, kind: str, refuse_url: str | None = None) -> None:
    owner_id = str(contact.owner_id)
    address = mail_address(db, owner_id)
    if not address:
        raise RuntimeError("the owner has no mail address")
    locale = language_of(db, owner_id)
    links = [("refuse_button", refuse_url)] if refuse_url else []
    links.append(("page_button", f"{base_url()}/account/emergency-folder"))
    _send(address, kind, locale, _values(db, contact, locale), links, None)


def _notify(db: Session, contact: EmergencyContact, kind: str) -> None:
    """Add a notification and a push to the mail. Quiet hours do not hold it back. Never raises."""
    from app.utils.user_notification import dispatch_user_notification

    try:
        locale = language_of(db, str(contact.owner_id))
        values = _values(db, contact, locale)
        dispatch_user_notification(
            str(contact.owner_id),
            EVENT,
            translate(f"emergency_mail.{kind}_subject", locale, **values)[:255],
            translate(f"emergency_mail.{kind}_push", locale, **values),
        )
    except Exception as exc:  # noqa: BLE001 - the mail is what counts
        logger.warning("Could not notify about an emergency folder: %s", type(exc).__name__)
