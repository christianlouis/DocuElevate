"""Receipt inbox by mail (#1649): send confirmed tax receipts to WISO Steuer-Box, Lexware Office, sevdesk and others.

A mail destination with ``receipt_inbox: true`` in its config sends nothing at intake. A document is sent when one
of its tax entries is confirmed, once per document and destination, with a telling attachment name built from
``attachment_name`` (default :data:`DEFAULT_PATTERN`). Rejecting or changing an entry later recalls nothing.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from email.utils import parseaddr
from typing import Any

from sqlalchemy.orm import Session

from app.utils.filename_utils import sanitize_filename
from app.utils.metadata_prompt import filename_date
from app.utils.tax_categories import FOLDER_NAMES_DE

logger = logging.getLogger(__name__)

CONFIG_KEY = "receipt_inbox"
PATTERN_KEY = "attachment_name"
#: Which program the inbox belongs to; only the form uses it, sending is the same for all.
PROGRAM_KEY = "receipt_program"
DEFAULT_PATTERN = "{date}_{sender}_{amount}_{category}.pdf"
PLACEHOLDERS = ("date", "sender", "amount", "category", "year", "title")
#: Status of a skipped intake delivery; delivery status treats "skipped" as resolved, not failed or waiting.
SKIPPED_REASON = "Skipped by rule: only confirmed tax receipts go to this receipt inbox"
#: Most documents one bulk send may queue.
MAX_BULK = 500


def _message_limit(file_bytes: int) -> int:
    """Return the size of a mail whose Base64 attachment has *file_bytes* (57 bytes become a line of 78)."""
    return file_bytes * 78 // 57


@dataclass(frozen=True)
class ReceiptProgram:
    """What the form fills in and explains for one tax or accounting program."""

    key: str
    label: str
    help_url: str
    #: Set when every customer sends to the same address; the program then knows them by the sender.
    recipient: str = ""
    recipient_example: str = ""
    max_message_size_bytes: int | None = None


#: Checked against the providers' own help pages on 2026-12-24. Hints: ``integrations.receipt_program_<key>``.
PROGRAMS = (
    ReceiptProgram("wiso", "WISO Steuer-Box", "https://www.buhl.de/steuer/so-funktionierts/steuer-box/"),
    ReceiptProgram(
        "lexware",
        "Lexware Office",
        "https://help.lexware.de/de-form/articles/617012-automatischen-belegempfang-per-e-mail-einrichten",
    ),
    ReceiptProgram(
        "sevdesk",
        "sevdesk",
        "https://hilfe.sevdesk.de/de/articles/9453113-belege-erfassen",
        recipient="autobox@sevdesk.email",
    ),
    ReceiptProgram("fastbill", "FastBill", "https://support.fastbill.com/hc/de/articles/225474647-Belege-erfassen"),
    ReceiptProgram(
        "buchhaltungsbutler",
        "BuchhaltungsButler",
        "https://wissen.buchhaltungsbutler.de/hc/de/articles/11443147763101-Belege-hochladen-und-verarbeiten",
        recipient_example="...@belege.buchhaltungsbutler.de",
        max_message_size_bytes=_message_limit(10_000_000),
    ),
)

_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")
_UNKNOWN = {"", "unknown", "unbekannt", "none", "null"}


def is_receipt_inbox(cfg: dict[str, Any] | None) -> bool:
    """Return whether a mail destination config is a receipt inbox."""
    return bool(cfg) and cfg.get(CONFIG_KEY) is True


def program_presets() -> list[dict[str, Any]]:
    """Return the known programs as plain data for the form."""
    return [{**asdict(program), "hint_key": f"integrations.receipt_program_{program.key}"} for program in PROGRAMS]


def valid_program(value: Any) -> bool:
    """Return whether *value* names a known program (empty: any other program)."""
    return value in (None, "") or any(value == program.key for program in PROGRAMS)


def valid_recipient(value: Any) -> bool:
    """Return whether *value* is one plain mail address (no display name, no header injection)."""
    text = str(value or "")
    if not text or len(text) > 254 or any(ch in text for ch in "\r\n,;<>\"' "):
        return False
    parsed = parseaddr(text)[1]
    if parsed != text or text.count("@") != 1:
        return False
    local, domain = text.split("@")
    return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".")


def validate_pattern(pattern: Any) -> str | None:
    """Return an error text for an unusable name pattern, or None when it is fine."""
    text = str(pattern or "")
    if not text or len(text) > 200:
        return "The attachment name pattern must have 1 to 200 characters"
    unknown = [name for name in _PLACEHOLDER_RE.findall(text) if name not in PLACEHOLDERS]
    if unknown or "{" in _PLACEHOLDER_RE.sub("", text) or "}" in _PLACEHOLDER_RE.sub("", text):
        return "Unknown placeholder in the attachment name; use " + ", ".join("{" + p + "}" for p in PLACEHOLDERS)
    return None


def confirmed_item(db: Session, file_id: int) -> Any | None:
    """Return the confirmed tax entry of a document (newest year first), or None."""
    from app.models import TaxItem

    return (
        db.query(TaxItem)
        .filter(TaxItem.file_id == file_id, TaxItem.status == "confirmed")
        .order_by(TaxItem.tax_year.desc(), TaxItem.id)
        .first()
    )


def _metadata(record: Any) -> dict[str, Any]:
    try:
        data = json.loads(getattr(record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _text(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return "" if text.lower() in _UNKNOWN else text


def _amount(cents: Any) -> str:
    if not isinstance(cents, int) or isinstance(cents, bool):
        return ""
    sign = "-" if cents < 0 else ""
    euros, rest = divmod(abs(cents), 100)
    return f"{sign}{euros}.{rest:02d}"


def _part(value: str) -> str:
    """Return *value* safe for a file name, with spaces as underscores."""
    return re.sub(r"\s+", "_", sanitize_filename(value).strip())


def attachment_name(record: Any, item: Any, pattern: str | None = None) -> str:
    """Return the attachment file name for *record* and its confirmed tax entry *item*.

    Every value is cleaned with ``sanitize_filename``; empty values leave no double underscores behind.
    """
    metadata = _metadata(record)
    found = filename_date(str(metadata.get("filename") or ""))
    created = getattr(record, "created_at", None)
    date = found or (created.date().isoformat() if isinstance(created, datetime) else "")
    values = {
        "date": date,
        "year": str(getattr(item, "tax_year", "") or (date[:4] if date else "")),
        "sender": _text(metadata.get("correspondent")) or _text(metadata.get("absender")),
        "amount": _amount(getattr(item, "amount_cents", None)),
        "category": FOLDER_NAMES_DE.get(str(getattr(item, "category", "") or ""), ""),
        "title": _text(metadata.get("title")),
    }
    template = pattern if pattern and validate_pattern(pattern) is None else DEFAULT_PATTERN
    filled = _PLACEHOLDER_RE.sub(lambda m: _part(values.get(m.group(1), "")), template)
    stem, ext = os.path.splitext(filled)
    stem = re.sub(r"[_\- ]{2,}", "_", stem).strip("_- ")
    name = sanitize_filename(f"{stem or f'Beleg_{record.id}'}{ext or '.pdf'}")
    return name if name.lower().endswith(".pdf") else f"{name}.pdf"


def receipt_destinations(db: Session, owner_id: str | None) -> list[Any]:
    """Return the owner's active mail destinations that are receipt inboxes."""
    from app.models import IntegrationDirection, IntegrationType, UserIntegration

    if not owner_id:
        return []
    rows = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.integration_type == IntegrationType.EMAIL,
            UserIntegration.is_active.is_(True),
        )
        .all()
    )
    result = []
    for row in rows:
        try:
            cfg = json.loads(row.config or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(cfg, dict) and is_receipt_inbox(cfg):
            result.append(row)
    return result


def already_sent(db: Session, file_id: int, integration_id: int) -> bool:
    """Return whether this destination already received the document."""
    from app.models import FileProcessingStep

    step = (
        db.query(FileProcessingStep)
        .filter_by(file_id=file_id, step_name=f"upload_to_user_integration_{integration_id}")
        .first()
    )
    return step is not None and step.status in ("success", "in_progress", "queued")


def delivery_path_of(record: Any) -> str | None:
    """Return the file to send for *record*: the processed PDF, else the stored original; None when gone."""
    for candidate in (getattr(record, "processed_file_path", None), getattr(record, "local_filename", None)):
        if candidate and os.path.isfile(str(candidate)):
            return str(candidate)
    return None


def plan_for_file(db: Session, record: Any) -> list[int]:
    """Return the receipt inboxes that still have to receive *record* (it must have a confirmed entry)."""
    if record is None or confirmed_item(db, int(record.id)) is None:
        return []
    return [
        int(row.id)
        for row in receipt_destinations(db, getattr(record, "owner_id", None))
        if not already_sent(db, int(record.id), int(row.id))
    ]


def queue_after_confirm(db: Session, file_id: int) -> int:
    """Queue the mail to every receipt inbox that has not received *file_id* yet; never raises."""
    try:
        from app.models import FileRecord
        from app.tasks.upload_to_user_integration import upload_to_user_integration

        record = db.get(FileRecord, file_id)
        targets = plan_for_file(db, record)
        path = delivery_path_of(record) if targets else None
        if not path:
            return 0
        for integration_id in targets:
            upload_to_user_integration.delay(path, integration_id, file_id)
        return len(targets)
    except Exception as exc:  # noqa: BLE001 - the confirmation is saved even when queueing fails
        logger.warning("Could not queue receipt mail for file %s (%s)", file_id, type(exc).__name__)
        return 0


def bulk_plan(
    db: Session, owner_id: str, integration_id: int, year: int, pattern: str | None = None
) -> list[dict[str, Any]]:
    """List the owner's documents with a confirmed entry for *year* that this inbox has not received yet."""
    from app.models import FileRecord, TaxItem

    rows = (
        db.query(TaxItem, FileRecord)
        .join(FileRecord, TaxItem.file_id == FileRecord.id)
        .filter(
            FileRecord.owner_id == owner_id,
            TaxItem.status == "confirmed",
            TaxItem.tax_year == year,
        )
        .order_by(FileRecord.id)
        .all()
    )
    plan: dict[int, dict[str, Any]] = {}
    for item, record in rows:
        if int(record.id) in plan or already_sent(db, int(record.id), integration_id):
            continue
        plan[int(record.id)] = {"file_id": int(record.id), "attachment": attachment_name(record, item, pattern)}
    return list(plan.values())[:MAX_BULK]
