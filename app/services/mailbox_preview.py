"""Show what a connected mailbox would bring in, before anything is collected (#1536).

The mailbox is opened read-only. Attachments are listed from the server's description of each mail; only small text
files and invoice XML are downloaded, because their content decides. Nothing is stored.
"""

from __future__ import annotations

import binascii
import email
import imaplib
import logging
import quopri
import time
from base64 import b64decode
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from app.tasks.imap_tasks import find_all_mail_folder
from app.utils.allowed_types import get_allowed_types_for_categories
from app.utils.einvoice import syntax_of
from app.utils.einvoice_pdf import is_xml
from app.utils.imap import IMAP_SOCKET_TIMEOUT_SECONDS, _shutdown_imap_connection
from app.utils.imap_bodystructure import (
    AttachmentPart,
    attachment_parts,
    joined_metadata,
    metadata_uid_and_structure,
)
from app.utils.junk_attachments import is_excluded_attachment
from app.utils.mail_collect import (
    MAX_TEXT_BYTES,
    REASON_TEXT,
    MailRules,
    accepted_type,
    is_text,
    sent_by_owner,
    since_criteria,
    skip_reason,
)
from app.utils.mail_oauth import XOAuth2Credential, imap_login
from app.utils.network import is_private_ip

logger = logging.getLogger(__name__)

#: The person waits for the answer, so a very full mailbox is shown in part, newest mails first.
BUDGET_SECONDS = 25
MAX_LISTED = 200
_BATCH = 100
_HEADERS = "(UID BODY.PEEK[HEADER.FIELDS (FROM TO CC BCC SUBJECT DATE)])"
_MAX_XML_BYTES = 2 * 1024 * 1024


class MailboxUnavailable(RuntimeError):
    """The mailbox could not be read. The caller shows its own text."""


def _header(message: Message, name: str) -> str:
    raw = str(message.get(name) or "")
    try:
        return str(make_header(decode_header(raw))).strip()
    except (LookupError, UnicodeDecodeError, ValueError):
        return raw.strip()


def _date(message: Message) -> str | None:
    try:
        moment = parsedate_to_datetime(str(message.get("Date") or ""))
    except (TypeError, ValueError):
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).isoformat()


def _literal(data: Any) -> bytes | None:
    return next((item[1] for item in data or [] if isinstance(item, tuple) and len(item) > 1), None)


def _content(mail: imaplib.IMAP4, uid: int, part: AttachmentPart) -> bytes | None:
    """Download one part and undo its transfer encoding."""
    status, data = mail.uid("fetch", str(uid), f"(BODY.PEEK[{part.section}])")
    raw = _literal(data) if status == "OK" else None
    if raw is None:
        return None
    if part.encoding == "base64":
        try:
            return b64decode(raw)
        except (binascii.Error, ValueError):
            return raw
    return quopri.decodestring(raw) if part.encoding == "quoted-printable" else raw


def _structures(mail: imaplib.IMAP4, uids: list[int]) -> dict[int, list[AttachmentPart] | None]:
    status, data = mail.uid("fetch", ",".join(map(str, uids)), "(UID BODYSTRUCTURE)")
    if status != "OK":
        raise MailboxUnavailable("The mailbox did not describe its mails")
    found: dict[int, list[AttachmentPart] | None] = {}
    for item in joined_metadata(data or []):
        uid, structure = metadata_uid_and_structure(item)
        if uid is not None and structure is not None:
            found[uid] = attachment_parts(structure)
    return found


def _select(mail: imaplib.IMAP4, host: str) -> None:
    """Open the folder the poller reads, read-only."""
    folder = find_all_mail_folder(mail) if "gmail" in host.lower() else None
    status, _data = mail.select(f'"{folder}"' if folder else "INBOX", readonly=True)
    if status != "OK":
        raise MailboxUnavailable("The mailbox could not be opened")


def _sort_parts(
    mail: imaplib.IMAP4,
    uid: int,
    parts: list[AttachmentPart],
    types: tuple[frozenset[str], frozenset[str]],
) -> tuple[list[AttachmentPart], list[tuple[AttachmentPart, str]]]:
    """Split the attachments of one mail into those that are collected and those left out, with the reason."""
    taken: list[AttachmentPart] = []
    left: list[tuple[AttachmentPart, str]] = []
    invoices: list[AttachmentPart] = []
    for part in parts:
        if is_xml(part.filename, part.mime_type):
            content = (
                _content(mail, uid, part)
                if part.size <= _MAX_XML_BYTES and not is_excluded_attachment(part.filename)
                else None
            )
            if content and syntax_of(content):
                invoices.append(part)
            continue
        if not accepted_type(part.filename, part.mime_type, *types):
            continue
        content = None
        if is_text(part.filename, part.mime_type) and part.size <= MAX_TEXT_BYTES:
            content = _content(mail, uid, part)
        reason = skip_reason(part.filename, part.mime_type, part.size, embedded=part.embedded, payload=content)
        if reason:
            left.append((part, reason))
        else:
            taken.append(part)
    # Next to a PDF the invoice data becomes part of that PDF.
    if not any(part.filename.lower().endswith(".pdf") for part in taken):
        taken += invoices
    return taken, left


def preview_mailbox(
    *,
    host: str,
    port: int,
    username: str,
    secret: str | XOAuth2Credential,
    rules: MailRules,
    categories: list[str],
    budget_seconds: float = BUDGET_SECONDS,
) -> dict[str, Any]:
    """Return the attachments that would be collected since ``rules.since``, newest mails first."""
    if is_private_ip(host):
        raise MailboxUnavailable("Private address")
    deadline = time.monotonic() + budget_seconds
    types = get_allowed_types_for_categories(categories)
    result: dict[str, Any] = {
        "since": rules.since.isoformat(),
        "mails": 0,
        "checked": 0,
        "unreadable": 0,
        "count": 0,
        "documents": [],
        "left_out": {},
        "left_out_texts": [],
    }
    mail: imaplib.IMAP4 | None = None
    try:
        mail = imaplib.IMAP4_SSL(host, port, timeout=IMAP_SOCKET_TIMEOUT_SECONDS)
        imap_login(mail, username, secret)
        _select(mail, host)
        status, data = mail.uid("search", None, *since_criteria(rules))
        if status != "OK":
            raise MailboxUnavailable("The mailbox could not be searched")
        uids = sorted((int(value) for value in ((data or [b""])[0] or b"").split()), reverse=True)
        result["mails"] = len(uids)
        for start in range(0, len(uids), _BATCH):
            if time.monotonic() >= deadline:
                break
            batch = uids[start : start + _BATCH]
            structures = _structures(mail, batch)
            for uid in batch:
                if time.monotonic() >= deadline:
                    break
                result["checked"] += 1
                parts = structures.get(uid)
                if parts is None:
                    result["unreadable"] += 1
                elif parts:
                    _add_mail(mail, uid, parts, types, rules, result)
        mail.logout()
        mail = None
    except (OSError, imaplib.IMAP4.error, EOFError) as exc:
        logger.warning("Mailbox preview failed: %s", type(exc).__name__)
        raise MailboxUnavailable("The mailbox did not answer") from exc
    finally:
        if mail is not None:
            _shutdown_imap_connection(mail)
    result["complete"] = result["checked"] == result["mails"]
    result["read_at"] = datetime.now(timezone.utc).isoformat()
    return result


def _add_mail(
    mail: imaplib.IMAP4,
    uid: int,
    parts: list[AttachmentPart],
    types: tuple[frozenset[str], frozenset[str]],
    rules: MailRules,
    result: dict[str, Any],
) -> None:
    status, data = mail.uid("fetch", str(uid), _HEADERS)
    message = email.message_from_bytes((_literal(data) if status == "OK" else None) or b"")
    if sent_by_owner(message, rules.own_address):
        return
    taken, left = _sort_parts(mail, uid, parts, types)
    name, address = parseaddr(_header(message, "From"))
    about = {"sender": (name or address)[:200], "subject": _header(message, "Subject")[:200], "date": _date(message)}
    result["count"] += len(taken)
    for part in taken:
        if len(result["documents"]) < MAX_LISTED:
            result["documents"].append({"filename": part.filename[:255], **about})
    for part, reason in left:
        result["left_out"][reason] = result["left_out"].get(reason, 0) + 1
        # Texts are the uncertain case, so the person can see which ones are missing.
        if reason == REASON_TEXT and len(result["left_out_texts"]) < MAX_LISTED:
            result["left_out_texts"].append({"filename": part.filename[:255], **about})
