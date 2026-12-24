"""What DocuElevate collects from a mailbox that a person connected by signing in (#1536).

A personal mailbox is not a scanner inbox: most of its attachments are logos, signatures and machine-made text
files.  The rules here decide what counts as a document.  The preview and the poller both use them, so the preview
shows what will really be collected.  Nothing in this module changes the mailbox.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from typing import Any

from app.utils.allowed_types import ALL_CATEGORIES, ALLOWED_EXTENSIONS
from app.utils.junk_attachments import JUNK_GROUPS, is_excluded_attachment, matches_any

#: How far back a newly connected mailbox is read. Older mails are never touched.
COLLECT_DAYS = 30

REASON_TEXT = "text"
REASON_PICTURE = "picture"
REASON_GENERATED = "generated"

#: Names that mail programs and servers give to parts nobody attached on purpose.
GENERATED_NAMES: tuple[str, ...] = (
    *JUNK_GROUPS["mail-system"],
    *JUNK_GROUPS["sophos-up2date"],
    "att[0-9]*.txt",
    "att[0-9]*.htm",
    "att[0-9]*.html",
    "noname*",
    "unnamed*",
    "signature.*",
    "disclaimer*.txt",
    "footer*.txt",
)

_PICTURE_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".svg", ".heic", ".heif"}
)
_TEXT_EXTENSIONS = frozenset({".txt", ".text", ".log", ".md", ".markdown"})
_TEXT_MIME_TYPES = frozenset({"text/plain", "text/markdown", "text/x-markdown"})
# Logos and icons are small. A picture placed inside the mail body gets a higher limit, but not an unlimited one:
# phones also place photographed receipts in the body.
_MIN_PICTURE_BYTES = 30 * 1024
_MIN_EMBEDDED_PICTURE_BYTES = 150 * 1024

#: Larger text files are data dumps or logs, never letters.
MAX_TEXT_BYTES = 256 * 1024
_MIN_TEXT_CHARS = 150
_MAX_TECHNICAL_SHARE = 0.3

_DOCUMENT_WORD = re.compile(
    r"rechnung|quittung|beleg|vertrag|bescheid|kündigung|mahnung|bestellung|bestätigung|lieferschein|angebot|"
    r"kontoauszug|police|versicherung|gutschrift|invoice|receipt|contract|agreement|statement|"
    r"\border\b|confirmation|insurance|reminder|\bquote\b|facture|contrat|reçu|factura|contrato|recibo|fattura|"
    r"contratto|ricevuta|factuur|overeenkomst",
    re.IGNORECASE,
)
_DATE = re.compile(
    r"\b(?:\d{1,2}[./-]\s?\d{1,2}[./-]\s?\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}\.?\s+[A-Za-zäöüéûç]{3,10}\.?,?\s+\d{4}|"
    r"[A-Z][a-z]{2,8}\s+\d{1,2},\s+\d{4})\b"
)
_AMOUNT = re.compile(
    r"(?:€|\$|£|\b(?:EUR|USD|CHF|GBP)\b)\s?\d|\d[.,]\d{2}\s?(?:€|\$|£|(?:EUR|USD|CHF|GBP|Euro)\b)", re.IGNORECASE
)
# Log lines, headers, settings, code, quoted-printable leftovers and separators.
_TECHNICAL_LINE = re.compile(
    r"^\s*(?:\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}|\[?\d{2}:\d{2}:\d{2}|[A-Z][a-z]{2}\s+\d+\s\d{2}:\d{2}:\d{2}|"
    r"(?:DEBUG|INFO|WARN(?:ING)?|ERROR|TRACE|FATAL)\b|[\w.-]+\s*=\s*\S|(?:X-|Received|Message-ID|DKIM)[\w-]*:|"
    r"[{}<>;#$/\\]|(?:import|function|def|class|var|const|SELECT|INSERT)\s|\S{60,}$)"
)


@dataclass(frozen=True)
class MailRules:
    """How one connected mailbox is read: from when on, whose it is, and whether AI may see its documents."""

    since: datetime
    own_address: str = ""
    ai_processing: bool = True


def collect_start(now: datetime | None = None) -> datetime:
    """Return the moment from which a mailbox that is switched on now is read."""
    return (now or datetime.now(timezone.utc)) - timedelta(days=COLLECT_DAYS)


def rules_for(account: Any) -> MailRules | None:
    """Return the rules of a ``UserImapAccount``; ``None`` for mailboxes that are read in full, as before."""
    since = getattr(account, "collect_since", None)
    if not isinstance(since, datetime):
        return None
    return MailRules(
        since=since if since.tzinfo else since.replace(tzinfo=timezone.utc),
        own_address=account.username or "",
        ai_processing=account.ai_processing is not False,
    )


def imap_date(since: datetime) -> str:
    """Return *since* as IMAP writes dates (always English month names, whatever the locale)."""
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return f"{since.day:02d}-{months[since.month - 1]}-{since.year}"


def since_criteria(rules: MailRules | None) -> tuple[str, ...]:
    """Return the extra ``UID SEARCH`` words that keep older mails out."""
    return ("SINCE", imap_date(rules.since)) if rules else ()


def start_uid(mail: Any, rules: MailRules, uidnext: int) -> int:
    """Return the first UID worth reading, so years of old mail are not walked through."""
    status, data = mail.uid("search", None, *since_criteria(rules))
    if status != "OK":
        raise RuntimeError("The mailbox could not be searched by date")
    uids = [int(value) for value in ((data or [b""])[0] or b"").split()]
    return min(uids, default=uidnext)


def category_keys(account: Any) -> list[str] | None:
    """Return the file types of a collecting mailbox without its own profile: everything DocuElevate can read."""
    return list(ALL_CATEGORIES) if rules_for(account) and account.profile_id is None else None


def sent_by_owner(message: Any, own_address: str) -> bool:
    """Return True for mail the person sent to others, and for drafts (Gmail keeps both in "All Mail").

    Mail somebody sends to themselves, such as a scan, is collected.
    """
    own = own_address.strip().lower()
    if not own:
        return False

    def addresses(*names: str) -> set[str]:
        values = [str(value) for name in names for value in (message.get_all(name) or [])]
        return {address.strip().lower() for _name, address in getaddresses(values)}

    return own in addresses("From") and own not in addresses("To", "Cc", "Bcc")


def accepted_type(filename: str, mime_type: str, mime_types: frozenset[str], extensions: frozenset[str]) -> bool:
    """Return True when the attachment has an allowed type, or is a PDF by its name."""
    extension = os.path.splitext(filename)[1].lower()
    return mime_type in mime_types or extension in extensions or extension == ".pdf"


def is_text(filename: str, mime_type: str) -> bool:
    """Return True for plain text, whose content has to be looked at. CSV and other known types are not."""
    extension = os.path.splitext(filename)[1].lower()
    return extension in _TEXT_EXTENSIONS or (mime_type in _TEXT_MIME_TYPES and extension not in ALLOWED_EXTENSIONS)


def text_is_document(filename: str, payload: bytes) -> bool:
    """Return True when a text file reads like an invoice, a contract or a letter.

    Strict on purpose, because text attachments are mostly signatures, logs and reports: it needs enough text, a word
    that names a kind of document, a date or an amount, and few lines that look like they came from a machine.
    """
    if len(payload) > MAX_TEXT_BYTES:
        return False
    if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = payload.decode("utf-16", errors="replace")
    else:
        try:
            text = payload.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = payload.decode("cp1252", errors="replace")
    if "\x00" in text:
        return False
    text = text.strip()
    lines = [line for line in text.splitlines() if line.strip()]
    if len(text) < _MIN_TEXT_CHARS or not lines:
        return False
    if sum(bool(_TECHNICAL_LINE.match(line)) for line in lines) / len(lines) > _MAX_TECHNICAL_SHARE:
        return False
    if not _DOCUMENT_WORD.search(f"{filename}\n{text}"):
        return False
    return bool(_DATE.search(text) or _AMOUNT.search(text))


def skip_reason(filename: str, mime_type: str, size: int, *, embedded: bool, payload: bytes | None) -> str | None:
    """Return why an attachment of an allowed type is not collected, or ``None`` when it is.

    ``embedded`` means the mail body refers to the part (it has a Content-ID). ``payload`` is only needed for text.
    """
    if matches_any(filename, GENERATED_NAMES) or is_excluded_attachment(filename):
        return REASON_GENERATED
    extension = os.path.splitext(filename)[1].lower()
    if extension in _PICTURE_EXTENSIONS or (mime_type.startswith("image/") and extension != ".pdf"):
        return REASON_PICTURE if size < (_MIN_EMBEDDED_PICTURE_BYTES if embedded else _MIN_PICTURE_BYTES) else None
    if is_text(filename, mime_type) and (payload is None or not text_is_document(filename, payload)):
        return REASON_TEXT
    return None
