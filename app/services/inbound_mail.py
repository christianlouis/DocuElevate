"""Mails that a mail provider delivers over HTTP and that become documents (#1557).

The way of a mail: :func:`receive` keeps the original in ``WORKDIR/inbound-mail`` and writes one row per address and
Message-ID. Mails from senders on the allow-list are queued, all others wait for a decision (:func:`decide`). The
worker then takes the attachments through the same durable intake as IMAP (:func:`process`), which links every
document to its mail (:func:`link_file`).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import Any

from sqlalchemy import exists, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AttentionItem, FileRecord, InboundAddress, InboundMail, InboundMailFile, MailStamp
from app.services import inbound_addresses, mail_copies
from app.services.account_deletion import DeletionBlocked, assert_account_active
from app.utils import attention_events

logger = logging.getLogger(__name__)

HELD, QUEUED, PROCESSING, DONE = "held", "queued", "processing", "done"
NO_DOCUMENTS, FAILED, REJECTED, EXPIRED = "no_documents", "failed", "rejected", "expired"
UNKNOWN_SENDER, SUSPICIOUS = "unknown_sender", "suspicious"
ALLOW, ONCE, REJECT = "allow", "once", "reject"
DECISIONS = (ALLOW, ONCE, REJECT)

MAX_HELD = 200  # per address; beyond that strangers cannot fill the disk
#: Provider of a mail that DocuElevate collected from a mailbox and kept because its owner wants that (#2118).
COLLECTED = "mailbox"
KEEP_DAYS = 30  # originals of mails that never became a document
MAX_ATTEMPTS = 5
STALE_AFTER = timedelta(minutes=15)
MAX_RECIPIENTS = 10
SPAM_SCORE = 5.0


class InvalidMail(ValueError):
    """The provider's request holds no readable mail."""


class HeldMailboxFull(RuntimeError):
    """Too many mails of unknown senders wait; the provider should try again later."""


@dataclass(frozen=True)
class IncomingMail:
    """The internal form every provider adapter produces."""

    provider: str
    raw: bytes
    recipients: list[str]
    #: Headers the receiving mail server added, for its spam and SPF verdict.
    verdict_headers: list[tuple[str, str]] = field(default_factory=list)
    fallback_id: str | None = None
    #: The provider's own checks say that the mail is spam or that its sender may be forged.
    suspicious: bool = False
    #: What the Cloudflare Email Worker says about its copy (#1634), and how many failed in a row.
    copy_result: str | None = None
    copy_failures: int = 0
    #: A value of the request that may be used only once.
    once_token: str | None = None


# ---------------------------------------------------------------------------
# Provider adapters
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _header_value(value: Any) -> str:
    """A value that cannot start a new header line."""
    return re.sub(r"[\r\n\x00]+", " ", _text(value)).strip()


def _postmark_headers(data: dict[str, Any]) -> list[tuple[str, str]]:
    rows = data.get("Headers")
    if not isinstance(rows, list):
        return []
    return [(_text(row.get("Name")), _header_value(row.get("Value"))) for row in rows if isinstance(row, dict)]


def _rebuild(data: dict[str, Any], headers: list[tuple[str, str]]) -> bytes:
    """Build a mail from Postmark's fields when the raw mail is not part of the request."""
    message = EmailMessage(policy=policy.SMTP)
    for name in ("From", "To", "Cc", "Subject", "Date"):
        if value := _header_value(data.get(name)):
            message[name] = value
    for name, value in headers:
        if name.lower() == "message-id" and value and "Message-ID" not in message:
            message["Message-ID"] = value
    message.set_content(_text(data.get("TextBody")))
    if html := _text(data.get("HtmlBody")):
        message.add_alternative(html, subtype="html")
    attachments = data.get("Attachments")
    for part in attachments if isinstance(attachments, list) else []:
        if not isinstance(part, dict):
            continue
        try:
            content = base64.b64decode(_text(part.get("Content")), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise InvalidMail("attachment is not valid base64") from exc
        main, _, sub = _header_value(part.get("ContentType")).partition(";")[0].strip().partition("/")
        if (
            not re.fullmatch(r"[\w.+-]+", main)
            or not re.fullmatch(r"[\w.+-]+", sub)
            or main in {"multipart", "message"}
        ):
            main, sub = "application", "octet-stream"
        message.add_attachment(
            content, maintype=main, subtype=sub, filename=_header_value(part.get("Name")) or "attachment"
        )
    return message.as_bytes()


def from_postmark(body: bytes) -> IncomingMail:
    """Read Postmark's inbound webhook, with or without "Include raw email content"."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise InvalidMail("not JSON") from exc
    if not isinstance(data, dict):
        raise InvalidMail("not a Postmark inbound message")
    headers = _postmark_headers(data)
    recipients = [_text(data.get("OriginalRecipient"))]
    for key in ("ToFull", "CcFull", "BccFull"):
        people = data.get(key)
        recipients += [
            _text(p.get("Email")) for p in (people if isinstance(people, list) else []) if isinstance(p, dict)
        ]
    raw = _text(data.get("RawEmail"))
    if not raw and not (data.get("From") or headers):
        raise InvalidMail("not a Postmark inbound message")
    return IncomingMail(
        provider="postmark",
        raw=raw.encode("utf-8", "surrogateescape") if raw else _rebuild(data, headers),
        recipients=recipients,
        verdict_headers=headers,
        fallback_id=_text(data.get("MessageID")) or None,
    )


def from_raw(body: bytes, recipients: list[str]) -> IncomingMail:
    """Read a plain RFC 822 mail; without *recipients* the mail's own headers are used."""
    message = message_from_bytes(body)
    if not message.keys():
        raise InvalidMail("not a mail")
    if not recipients:
        values = [str(v) for name in ("Delivered-To", "To", "Cc") for v in message.get_all(name, [])]
        recipients = [address for _name, address in getaddresses(values)]
    verdict = [(name, str(value)) for name, value in message.items()]
    return IncomingMail(provider="raw", raw=body, recipients=recipients, verdict_headers=verdict)


def _cloudflare_doubts_sender(message: Message) -> bool:
    """Whether Cloudflare could not confirm the sender; also when its result is missing or unreadable.

    Cloudflare puts its ``Authentication-Results`` field above all others. Only the first one counts: any field
    further down may come from the sender, whatever name it carries.
    """
    fields = message.get_all("Authentication-Results", [])
    # Comments and quoted parts can hold text of the sender, for example a semicolon and a false result.
    value = re.sub(r'"(?:\\.|[^"\\])*"|\([^()]*\)', "", str(fields[0])) if fields else ""
    server, *parts = value.lower().split(";")
    if server.split()[:1] != ["mx.cloudflare.net"]:
        return True
    results: dict[str, set[str]] = {}
    for part in parts:
        if found := re.match(r"\s*(spf|dkim|dmarc)\s*=\s*([a-z]+)", part):
            results.setdefault(found[1], set()).add(found[2])
    if dmarc := results.get("dmarc", set()) - {"none"}:
        return dmarc != {"pass"}
    # The sender's domain has no DMARC policy: then one of the two other checks has to confirm the mail.
    return "pass" not in results.get("spf", set()) | results.get("dkim", set())


def from_cloudflare(
    body: bytes, recipients: list[str], copy_result: str | None = None, copy_failures: str | None = None
) -> IncomingMail:
    """Read the mail that the Email Worker in ``examples/cloudflare-email-worker`` passes on."""
    mail = from_raw(body, recipients)
    return replace(
        mail,
        provider="cloudflare",
        verdict_headers=[],
        suspicious=copy_result == mail_copies.AUTH or _cloudflare_doubts_sender(message_from_bytes(body)),
        copy_result=copy_result if copy_result in mail_copies.RESULTS else None,
        copy_failures=int(copy_failures) if re.fullmatch(r"[0-9]{1,6}", copy_failures or "") else 0,
    )


# ---------------------------------------------------------------------------
# Receiving
# ---------------------------------------------------------------------------


def _decoded(message: Message, name: str) -> str:
    raw = message.get(name)
    if raw is None:
        return ""
    try:
        value = str(make_header(decode_header(str(raw))))
    except (LookupError, ValueError):
        value = str(raw)
    # Control and direction characters could make a sender or subject look like another one.
    value = "".join(char if char.isprintable() else " " for char in value)
    return " ".join(value.split())


def sender_of(message: Message) -> str:
    """The address in From, or an empty string when there is not exactly one."""
    if len(message.get_all("From", [])) != 1:
        return ""
    people = getaddresses([str(message["From"])])
    address = people[0][1] if len(people) == 1 else ""
    return address.strip().lower()[:320] if parseaddr(address)[1] and address.count("@") == 1 else ""


def looks_suspicious(headers: list[tuple[str, str]]) -> bool:
    """Whether the receiving server marked the mail as spam or its sender as forged."""
    for key, value in ((name.lower(), raw.strip().lower()) for name, raw in headers):
        if key == "x-spam-status" and value.startswith("yes"):
            return True
        if key == "x-spam-flag" and value.startswith("yes"):
            return True
        if key == "x-spam-score":
            try:
                if float(value) >= SPAM_SCORE:
                    return True
            except ValueError:
                continue
        if key == "received-spf" and value.startswith(("fail", "softfail")):
            return True
    return False


def _storage_dir() -> Path:
    return Path(settings.workdir) / "inbound-mail"


def _store(raw: bytes) -> Path:
    """Write the original mail and flush it to disk before the provider gets its answer."""
    folder = _storage_dir()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{uuid.uuid4().hex}.eml"
    descriptor, temporary = tempfile.mkstemp(prefix=".mail-", dir=folder)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def raw_file(mail: InboundMail) -> Path | None:
    """The stored original of *mail*, only from the folder made for it."""
    if not mail.raw_path:
        return None
    path = Path(str(mail.raw_path))
    if path.is_symlink() or path.resolve().parent != _storage_dir().resolve() or not path.is_file():
        return None
    return path


def _matching_addresses(db: Session, recipients: list[str]) -> list[InboundAddress]:
    parts = {part for value in recipients if (part := inbound_addresses.local_part_of(value))}
    if not parts:
        return []
    query = db.query(InboundAddress).filter(InboundAddress.local_part.in_(sorted(parts)[:MAX_RECIPIENTS]))
    return query.order_by(InboundAddress.id).all()


def receive(db: Session, incoming: IncomingMail) -> list[InboundMail]:
    """Store *incoming* once for every known address it was sent to and return the new mails.

    Unknown addresses are ignored and deliveries seen before create nothing. Raises :class:`HeldMailboxFull` when
    too many mails of strangers wait at one address.
    """
    message = message_from_bytes(incoming.raw)
    message_id = str(message.get("Message-ID") or "").strip() or incoming.fallback_id
    key = hashlib.sha256(message_id.encode("utf-8", "replace") if message_id else incoming.raw).hexdigest()
    sender, subject = sender_of(message), _decoded(message, "Subject")[:255]
    suspicious = incoming.suspicious or looks_suspicious(incoming.verdict_headers)
    created: list[InboundMail] = []
    full = False
    for address in _matching_addresses(db, incoming.recipients):
        if db.query(InboundMail.id).filter_by(address_id=address.id, message_key=key).first():
            continue
        if not inbound_addresses.ensure_tribe_owner(db, address):
            continue
        try:
            assert_account_active(db, str(address.owner_id))
        except DeletionBlocked:
            continue
        shops = address.kind == mail_copies.SHOPS
        if shops and incoming.copy_failures:
            mail_copies.note_failures(db, address, incoming.copy_failures)
        reason = None
        if suspicious:
            reason = SUSPICIOUS
        elif address.hold_unknown and not inbound_addresses.sender_allowed(address, sender):
            reason = UNKNOWN_SENDER
        if reason and db.query(InboundMail.id).filter_by(address_id=address.id, state=HELD).count() >= MAX_HELD:
            full = True
            continue
        path = _store(incoming.raw)
        mail = InboundMail(
            address_id=address.id,
            owner_id=address.owner_id,
            provider=incoming.provider,
            message_key=key,
            sender=sender,
            subject=subject,
            raw_path=str(path),
            size=len(incoming.raw),
            state=HELD if reason else QUEUED,
            hold_reason=reason,
            copy_result=incoming.copy_result if shops else None,
        )
        db.add(mail)
        try:
            db.flush()
            if reason:
                mail.attention_item_id = _ask(db, mail, address)
            db.commit()
        except IntegrityError:  # the same mail arrived twice at the same moment
            db.rollback()
            path.unlink(missing_ok=True)
            continue
        except BaseException:
            db.rollback()
            path.unlink(missing_ok=True)
            raise
        created.append(mail)
    if full:
        raise HeldMailboxFull
    return created


def _ask(db: Session, mail: InboundMail, address: InboundAddress) -> int:
    from app.utils.attention_items import produce_mail

    return int(produce_mail(db, mail, address).id)


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------


def decide(db: Session, mail: InboundMail, decision: str) -> bool:
    """Apply *decision* to a waiting mail; returns whether it has to be processed now. The caller commits.

    A failed mail can be processed again with :data:`ONCE`. Returns ``False`` when there is nothing to decide.
    """
    if decision not in DECISIONS:
        raise ValueError(decision)
    if mail.state != HELD and not (mail.state == FAILED and decision == ONCE):
        return False
    if decision == REJECT:
        mail.state = REJECTED
        return False
    if decision == ALLOW and mail.sender:
        address = db.get(InboundAddress, mail.address_id)
        senders = inbound_addresses.allowed_senders(address)
        if mail.sender not in senders and len(senders) < inbound_addresses.MAX_SENDERS:
            address.allowed_senders = json.dumps([*senders, mail.sender])
    mail.state, mail.attempts, mail.error = QUEUED, 0, None
    return True


def close_question(db: Session, mail: InboundMail, actor: str | None, state: str = "answered") -> None:
    """Close the open "Needs you" item of *mail* after a decision on the page. The caller commits."""
    item = db.get(AttentionItem, mail.attention_item_id) if mail.attention_item_id else None
    if item is not None and item.state == "open":
        item.state = state
        item.answered_by = actor
        item.answered_via = "web" if actor else None
        item.answered_at = datetime.now(timezone.utc)
        if state == "answered":
            attention_events.announce_answered(db, item)


def enqueue(mail_id: int) -> None:
    """Start processing; when the broker is down the sweep picks the mail up later."""
    from app.tasks.inbound_mail import process_inbound_mail

    try:
        process_inbound_mail.delay(mail_id)
    except Exception as exc:  # noqa: BLE001 - the mail is stored, the sweep finds it
        logger.warning("Could not queue incoming mail %s: %s", mail_id, type(exc).__name__)


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------


def _over_quota(db: Session, owner_id: str, source_id: int | None) -> bool:
    """Return whether the plan takes no documents now; the source decides which Tribe pays (#1503)."""
    if not settings.multi_user_enabled:
        return False
    from app.utils.subscription import QuotaExceeded, check_upload_allowed, get_user_tier_id

    try:
        check_upload_allowed(db, owner_id, get_user_tier_id(db, owner_id), source_id)
    except QuotaExceeded:
        return True
    return False


def process(db: Session, mail_id: int) -> str:
    """Hand the attachments of one queued mail to the document pipeline; returns the mail's state.

    Safe to repeat: the row is claimed first, and the intake keys attachments by mail and position.
    """
    from app.tasks.imap_tasks import fetch_attachments_and_enqueue
    from app.utils.workdir_capacity import intake_allowed

    mail = db.get(InboundMail, mail_id)
    if mail is None:
        return "missing"
    address = db.get(InboundAddress, mail.address_id) if mail.address_id else None
    if mail.state != QUEUED or address is None:
        return str(mail.state)
    if not inbound_addresses.ensure_tribe_owner(db, address) or not intake_allowed():
        return QUEUED
    owner_id = str(address.owner_id)
    if _over_quota(db, owner_id, address.integration_id):
        # Kept, like mail during a paused plan, and taken in once the plan allows it.
        mail.error = "quota"
        db.commit()
        return QUEUED
    claimed = (
        db.query(InboundMail)
        .filter(InboundMail.id == mail_id, InboundMail.state == QUEUED)
        .update(
            {
                InboundMail.state: PROCESSING,
                InboundMail.owner_id: owner_id,
                InboundMail.attempts: InboundMail.attempts + 1,
                InboundMail.updated_at: datetime.now(timezone.utc),
            },
            synchronize_session=False,
        )
    )
    source_id = address.integration_id
    db.commit()
    if not claimed:
        return PROCESSING
    db.refresh(mail)
    error = None
    try:
        path = raw_file(mail)
        if path is None:
            raise FileNotFoundError("stored mail is missing")
        found = fetch_attachments_and_enqueue(
            message_from_bytes(path.read_bytes()),
            owner_id=owner_id,
            source_integration_id=source_id,
            ingestion_prefix=f"inbound:{mail_id}",
            inbound_mail_id=mail_id,
        )
        state = DONE if found else NO_DOCUMENTS
    except Exception as exc:  # noqa: BLE001 - any failure is retried by the sweep, then shown to the user
        db.rollback()
        logger.warning("Incoming mail %s could not be processed: %s", mail_id, type(exc).__name__)
        state, error = QUEUED if mail.attempts < MAX_ATTEMPTS else FAILED, type(exc).__name__
    mail.state, mail.error = state, error
    # An address for shops gets a lot of mail without a document (#1634): only the line in the list stays.
    obsolete = raw_file(mail) if state == NO_DOCUMENTS and address.kind == mail_copies.SHOPS else None
    if obsolete:
        mail.raw_path = None
    db.commit()
    if obsolete:
        obsolete.unlink(missing_ok=True)
    return state


def link_file(db: Session, mail_id: Any, file_id: int) -> None:
    """Remember that *file_id* came out of mail *mail_id*. The caller commits."""
    if not isinstance(mail_id, int) or db.get(InboundMail, mail_id) is None:
        return
    if not db.query(InboundMailFile.id).filter_by(mail_id=mail_id, file_id=file_id).first():
        db.add(InboundMailFile(mail_id=mail_id, file_id=file_id))


def keep_collected(db: Session, owner_id: str, raw: bytes) -> int:
    """Store a mail collected from a mailbox of *owner_id* and return its id (#2118). Commits.

    The content is the key, not the Message-ID: a sender chooses that one, and a repeated one must not make a
    document name a mail it did not come with.
    """
    key = hashlib.sha256(raw).hexdigest()
    known = db.query(InboundMail).filter_by(owner_id=owner_id, provider=COLLECTED, message_key=key).first()
    if known is not None and raw_file(known) is not None:
        return int(known.id)
    message = message_from_bytes(raw)
    path = _store(raw)
    try:
        mail = known or InboundMail(owner_id=owner_id, provider=COLLECTED, message_key=key, state=DONE)
        mail.sender, mail.subject = sender_of(message), _decoded(message, "Subject")[:255]
        mail.raw_path, mail.size = str(path), len(raw)
        db.add(mail)
        db.commit()
    except BaseException:
        db.rollback()
        path.unlink(missing_ok=True)
        raise
    return int(mail.id)


def _forget_shop_mails(db: Session, before: datetime) -> None:
    """Delete the lines of old mails to addresses for shops that brought no document (#1634). The caller commits."""
    shops = db.query(InboundAddress.id).filter(InboundAddress.kind == mail_copies.SHOPS)
    db.query(InboundMail).filter(
        InboundMail.address_id.in_(shops),
        InboundMail.state.in_((NO_DOCUMENTS, REJECTED, EXPIRED)),
        InboundMail.raw_path.is_(None),
        InboundMail.received_at < before,
        InboundMail.id.notin_(db.query(InboundMailFile.mail_id)),
    ).delete(synchronize_session=False)


def sweep(db: Session) -> dict[str, Any]:
    """Restart what got stuck and remove originals that never became a document."""
    now = datetime.now(timezone.utc)
    db.query(InboundMail).filter(InboundMail.state == PROCESSING, InboundMail.updated_at < now - STALE_AFTER).update(
        {InboundMail.state: QUEUED}, synchronize_session=False
    )
    db.commit()
    waiting = (
        db.query(InboundMail.id)
        .filter(InboundMail.state == QUEUED, InboundMail.received_at < now - timedelta(minutes=2))
        .order_by(InboundMail.updated_at, InboundMail.id)
        .limit(100)
        .all()
    )
    old = (
        db.query(InboundMail)
        .filter(
            or_(InboundMail.state.in_((HELD, REJECTED, NO_DOCUMENTS, FAILED)), InboundMail.provider == COLLECTED),
            InboundMail.raw_path.isnot(None),
            ~exists().where(InboundMailFile.mail_id == InboundMail.id),
            InboundMail.received_at < now - timedelta(days=KEEP_DAYS),
        )
        .limit(500)
        .all()
    )
    paths = []
    for mail in old:
        if path := raw_file(mail):
            paths.append(path)
        if mail.provider == COLLECTED:
            db.delete(mail)
            continue
        mail.raw_path = None
        if mail.state in {HELD, FAILED}:
            mail.state = EXPIRED
            close_question(db, mail, None, "expired")
    db.flush()
    _forget_shop_mails(db, now - timedelta(days=KEEP_DAYS))
    db.commit()
    for path in paths:
        path.unlink(missing_ok=True)
    return {"queued": len(waiting), "removed": len(paths), "ids": [int(row.id) for row in waiting]}


# ---------------------------------------------------------------------------
# The original mail of a document
# ---------------------------------------------------------------------------


def _owns(db: Session, file_id: int, user_id: str | None) -> bool:
    from app.utils.trash import with_trashed
    from app.utils.user_scope import has_file_role

    record = with_trashed(db.query(FileRecord).filter(FileRecord.id == file_id)).first()
    return record is not None and has_file_role(record, user_id, db, "owner")


def mail_of_document(db: Session, file_id: int, user_id: str | None) -> InboundMail | None:
    """The mail *file_id* arrived with, if *user_id* may read it.

    The original holds the letter itself and every attachment. Being allowed to see one document is not enough:
    the person has to own all documents that came out of the mail. When one of them was deleted for good, nobody can
    tell any more whose it was, so only the person who received the mail may read it. The same goes for a mail from
    somebody's own mailbox, whoever owns the documents by now.
    """
    link = db.query(InboundMailFile).filter_by(file_id=file_id).order_by(InboundMailFile.id).first()
    mail = db.get(InboundMail, link.mail_id) if link else None
    if mail is None or raw_file(mail) is None:
        return None
    if (mail.document_deleted or mail.provider == COLLECTED) and mail.owner_id != user_id:
        return None
    siblings = [int(row.file_id) for row in db.query(InboundMailFile.file_id).filter_by(mail_id=mail.id)]
    return mail if all(_owns(db, sibling, user_id) for sibling in siblings) else None


def stamp_of_mail(db: Session, mail: InboundMail) -> MailStamp | None:
    """The time stamp on the received mail, if it has one."""
    return db.query(MailStamp).filter_by(mail_id=mail.id).first()


def discard_mails(db: Session, address: InboundAddress) -> list[Path]:
    """Drop the mails of a given-up address that never became a document; returns their files.

    The caller commits and then deletes the files.
    """
    paths = []
    for mail in db.query(InboundMail).filter(InboundMail.address_id == address.id).all():
        if db.query(InboundMailFile.id).filter_by(mail_id=mail.id).first():
            mail.address_id = None
            continue
        if path := raw_file(mail):
            paths.append(path)
        close_question(db, mail, None, "obsolete")
        db.delete(mail)
    db.flush()
    return paths


def drop_originals_of_files(db: Session, file_ids: list[int], *, keep_for_others: bool = False) -> list[Path]:
    """Forget the originals of mails whose documents are deleted for good: they hold the same content.

    Nothing at all stays of a mail that was collected from a mailbox (#2118).
    With *keep_for_others* a mail stays as proof while another document that came with it exists (#2083).
    The caller commits and then deletes the returned files.
    """
    if not file_ids:
        return []
    mails = (
        db.query(InboundMail)
        .join(InboundMailFile, InboundMailFile.mail_id == InboundMail.id)
        .filter(InboundMailFile.file_id.in_(file_ids), InboundMail.raw_path.isnot(None))
        .all()
    )
    if keep_for_others:
        others = db.query(InboundMailFile.mail_id).filter(
            InboundMailFile.mail_id.in_([mail.id for mail in mails]), InboundMailFile.file_id.notin_(file_ids)
        )
        needed = {int(mail_id) for (mail_id,) in others}
        for mail in mails:
            mail.document_deleted = mail.document_deleted or mail.id in needed
        mails = [mail for mail in mails if mail.id not in needed]
    paths = [path for mail in mails if (path := raw_file(mail))]
    for mail in mails:
        mail.raw_path = None
    db.query(MailStamp).filter(MailStamp.mail_id.in_([mail.id for mail in mails])).delete(synchronize_session=False)
    collected = [mail.id for mail in mails if mail.provider == COLLECTED]
    db.query(InboundMailFile).filter(
        or_(InboundMailFile.file_id.in_(file_ids), InboundMailFile.mail_id.in_(collected))
    ).delete(synchronize_session=False)
    for mail in mails:
        if mail.id in collected:
            db.delete(mail)
    db.flush()
    return paths


def originals_of_owner(db: Session, owner_id: str) -> list[Path]:
    """Files of all mails of *owner_id*, for the account deletion."""
    mails = db.query(InboundMail).filter(InboundMail.owner_id == owner_id, InboundMail.raw_path.isnot(None))
    return [path for mail in mails if (path := raw_file(mail))]


def documents_of(db: Session, mail_ids: list[int], user_id: str | None) -> dict[int, list[dict[str, Any]]]:
    """Documents per mail that *user_id* may open."""
    from app.utils.user_scope import has_file_role

    result: dict[int, list[dict[str, Any]]] = {mail_id: [] for mail_id in mail_ids}
    rows = (
        db.query(InboundMailFile.mail_id, FileRecord)
        .join(FileRecord, FileRecord.id == InboundMailFile.file_id)
        .filter(InboundMailFile.mail_id.in_(mail_ids))
        .order_by(FileRecord.id)
        .all()
    )
    for mail_id, record in rows:
        if has_file_role(record, user_id, db):
            title = record.document_title or record.original_filename or f"#{record.id}"
            result[int(mail_id)].append({"id": int(record.id), "title": title})
    return result
