"""User-facing summary of a processed document for API clients.

The file detail API historically returned only technical processing data.
Clients such as the mobile app also need to show *what* a document is and
*where* it was delivered.  These helpers build that view from data that is
already stored on the file record, without touching the file system.
"""

import json
import logging
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.models import (
    DocumentRecipient,
    FileDestinationLink,
    FileRecord,
    IntegrationDirection,
    UserIntegration,
    UserProfile,
)
from app.utils.destination_links import safe_link
from app.utils.i18n import translate
from app.utils.money import parse_money
from app.utils.paperless_fields import document_date
from app.utils.tribe_people import readable_name

logger = logging.getLogger(__name__)

# Maximum number of characters of extracted text returned inline.
TEXT_EXCERPT_LENGTH = 2000

# Scalar metadata fields that are safe and useful to show to the document owner.
_SCALAR_FIELDS: dict[str, tuple[str, ...]] = {
    "title": ("title",),
    "document_type": ("document_type",),
    "date": ("date",),
    "sender": ("correspondent", "absender"),
    "recipient": ("empfaenger",),
    "amount": ("betrag",),
    "language": ("language",),
    "filename": ("filename",),
}

_UNKNOWN_VALUES = {"", "unknown", "unbekannt", "n/a", "none", "null"}

# Friendly names for system-wide destinations (``upload_to_<key>`` steps).
BUILTIN_DESTINATION_LABELS: dict[str, str] = {
    "dropbox": "Dropbox",
    "nextcloud": "Nextcloud",
    "paperless": "Paperless-ngx",
    "google_drive": "Google Drive",
    "onedrive": "OneDrive",
    "s3": "S3",
    "s3_secondary": "S3 (secondary)",
    "webdav": "WebDAV",
    "ftp": "FTP",
    "sftp": "SFTP",
    "email": "Email",
    "notion": "Notion",
    "sharepoint": "SharePoint",
    "icloud": "iCloud Drive",
    "rclone": "rclone",
}

_USER_INTEGRATION_PREFIX = "user_integration_"

#: Services that are reached over a general protocol, by the end of their host name.
_BRAND_HOSTS = {
    "amazonaws.com": "amazon_s3",
    "your-objectstorage.com": "hetzner",
    "your-storagebox.de": "hetzner",
}


def destination_brand(kind: str | None, config: str | None = None) -> str | None:
    """Return whose logo stands for a destination: *kind* itself, or the service behind S3, SFTP, FTP and WebDAV.

    Args:
        kind: Type of the destination in lower case, e.g. ``dropbox`` or ``s3``.
        config: The non-sensitive settings of a personal destination as JSON.
    """
    if kind not in ("s3", "sftp", "ftp", "webdav"):
        return kind
    try:
        values = json.loads(config or "{}")
    except ValueError:
        return kind
    if not isinstance(values, dict):
        return kind
    address = str(values.get("endpoint_url") or values.get("url") or values.get("host") or "")
    if not address:
        return "amazon_s3" if kind == "s3" and config else kind
    try:
        host = urlsplit(address if "://" in address else f"//{address}").hostname or ""
    except ValueError:
        return kind
    return next((brand for end, brand in _BRAND_HOSTS.items() if host == end or host.endswith(f".{end}")), kind)


def destination_label(key: str, own_destinations: dict[int, str]) -> str | None:
    """Resolve destination names only from the caller's own integration labels."""
    if key.startswith(_USER_INTEGRATION_PREFIX):
        suffix = key.removeprefix(_USER_INTEGRATION_PREFIX)
        if not suffix.isdecimal() or len(suffix) > 18:
            return None
        return own_destinations.get(int(suffix))
    return BUILTIN_DESTINATION_LABELS.get(key, key.replace("_", " ").title())


def _clean_scalar(value: Any) -> str | None:
    """Return a trimmed string for scalar metadata values, or None if empty/unknown."""
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    text = str(value).strip()
    if text.lower() in _UNKNOWN_VALUES:
        return None
    return text[:500]


def _money(cents: Any, currency: Any, language: str | None) -> str | None:
    """Write cents as an amount, with a decimal point for English documents and a comma otherwise."""
    if not isinstance(cents, int) or isinstance(cents, bool):
        return None
    number = f"{cents / 100:,.2f}"
    if not (language or "").lower().startswith("en"):
        number = number.translate(str.maketrans(",.", ".,"))
    return f"{number} {_clean_scalar(currency) or 'EUR'}"


def amount_from_metadata(metadata: dict[str, Any]) -> str | None:
    """Return the amount of the document when the metadata leaves no doubt which one it is, else None."""
    language = _clean_scalar(metadata.get("language"))
    amounts = metadata.get("monetary_amounts")
    amounts = amounts if isinstance(amounts, list) else []
    # Electronic invoices name each amount, so there is nothing to guess.
    named = {str(entry.get("label")): entry for entry in amounts if isinstance(entry, dict)}
    for label in ("payable", "gross"):
        if label in named:
            return _money(named[label].get("amount_cents"), named[label].get("currency"), language)

    facts = metadata.get("facts")
    due = {
        _money(fact.get("amount_cents"), fact.get("currency"), language)
        for fact in (facts if isinstance(facts, list) else [])
        if isinstance(fact, dict) and fact.get("kind") == "payment_due"
    } - {None}
    if due:
        return due.pop() if len(due) == 1 else None
    texts = {text for text in (_clean_scalar(entry) for entry in amounts) if text}
    return texts.pop() if len(texts) == 1 and not named else None


def build_document_summary(file_record: FileRecord) -> dict[str, Any]:
    """Build the human-readable summary of a document from its AI metadata.

    Args:
        file_record: The (already owner-scoped) file record.

    Returns:
        A dict with ``title``, ``document_type``, ``date``, ``sender``,
        ``recipient``, ``amount``, ``language``, ``filename`` (each a string or
        None) and ``tags`` (list of strings).
    """
    metadata: dict[str, Any] = {}
    if file_record.ai_metadata:
        try:
            parsed = json.loads(file_record.ai_metadata)
            if isinstance(parsed, dict):
                metadata = parsed
        except (TypeError, ValueError):
            logger.warning("Could not parse ai_metadata for file %s", file_record.id)

    summary: dict[str, Any] = {}
    for field, keys in _SCALAR_FIELDS.items():
        summary[field] = next((v for v in (_clean_scalar(metadata.get(k)) for k in keys) if v), None)

    if not summary["title"]:
        summary["title"] = _clean_scalar(file_record.document_title)
    # The extraction asks for neither a "date" nor a "betrag" field; both are in other fields.
    summary["date"] = summary["date"] or document_date(metadata)
    summary["amount"] = summary["amount"] or amount_from_metadata(metadata)
    edited = metadata.get("edited_fields")
    edited = edited if isinstance(edited, list) else []
    if "absender" in edited:  # a person's correction wins over the correspondent the AI chose
        summary["sender"] = _clean_scalar(metadata.get("absender")) or summary["sender"]
    if "betrag" in edited and summary["amount"] and (money := parse_money(summary["amount"])):
        summary["amount"] = _money(*money, language=_clean_scalar(metadata.get("language")))

    raw_tags = metadata.get("tags")
    if isinstance(raw_tags, str):
        raw_tags = [t for t in raw_tags.split(",")]
    tags: list[str] = []
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            cleaned = _clean_scalar(tag)
            if cleaned and cleaned not in tags:
                tags.append(cleaned)
    summary["tags"] = tags[:20]
    return summary


def build_text_excerpt(file_record: FileRecord) -> dict[str, Any]:
    """Return the beginning of the extracted text and the full text length."""
    text = (file_record.ocr_text or "").strip()
    return {
        "text_excerpt": text[:TEXT_EXCERPT_LENGTH] or None,
        "text_length": len(text),
    }


def _recipient_places(
    db: Session, file_record: FileRecord, integration_ids: set[int]
) -> dict[int, tuple[UserIntegration, str]]:
    """Return the destinations that belong to people the document is for, each with the name of its person."""
    if not integration_ids:
        return {}
    rows = (
        db.query(UserIntegration, UserProfile.display_name)
        .join(DocumentRecipient, DocumentRecipient.user_id == UserIntegration.owner_id)
        .outerjoin(UserProfile, UserProfile.user_id == UserIntegration.owner_id)
        .filter(
            DocumentRecipient.file_id == file_record.id,
            UserIntegration.id.in_(integration_ids),
            UserIntegration.direction == IntegrationDirection.DESTINATION,
        )
        .all()
    )
    return {int(row.id): (row, readable_name(name, str(row.owner_id))) for row, name in rows}


def label_destinations(
    db: Session,
    file_record: FileRecord,
    destinations: list[dict[str, Any]],
    *,
    viewer_id: str | None = None,
    locale: str | None = None,
) -> list[dict[str, Any]]:
    """Add a human-readable ``label``, ``kind``, ``brand`` and ``url`` to each delivery destination.

    ``brand`` says whose logo stands for it (see ``destination_brand``).

    ``url`` is the stored link to the document at that destination (see
    ``app.utils.destination_links``), or None when none is known.

    Personal destinations (``user_integration_<id>``) are labelled with the
    integration's name, but only for integrations owned by the file's owner, so
    another tenant's integration name can never be revealed. A copy that went to
    a person the document is for is named after the service and that person
    ("Dropbox of Julia"), and only for the owner of the document.

    Args:
        db: Database session.
        file_record: The (already owner-scoped) file record.
        destinations: Entries from ``summarize_destinations``.
        viewer_id: Owner id of the person who looks at the document.
        locale: Language of the labels that are not names.

    Returns:
        New list of destination dicts with these keys added.
    """
    integration_ids: set[int] = set()
    for dest in destinations:
        key = str(dest.get("destination") or "")
        suffix = key.removeprefix(_USER_INTEGRATION_PREFIX)
        if key.startswith(_USER_INTEGRATION_PREFIX) and suffix.isdigit():
            integration_ids.add(int(suffix))

    integrations: dict[int, UserIntegration] = {}
    if integration_ids and file_record.owner_id:
        rows = (
            db.query(UserIntegration)
            .filter(
                UserIntegration.id.in_(integration_ids),
                UserIntegration.owner_id == file_record.owner_id,
                UserIntegration.direction == IntegrationDirection.DESTINATION,
            )
            .all()
        )
        integrations = {int(row.id): row for row in rows}
    sees_people = viewer_id is not None and viewer_id == file_record.owner_id
    others = _recipient_places(db, file_record, integration_ids - integrations.keys()) if sees_people else {}

    links: dict[str, str] = {}
    if destinations:
        for link in db.query(FileDestinationLink).filter(FileDestinationLink.file_id == file_record.id).all():
            safe = safe_link(link.url)
            if safe:
                links[str(link.destination)] = safe

    labelled = []
    for dest in destinations:
        key = str(dest.get("destination") or "")
        suffix = key.removeprefix(_USER_INTEGRATION_PREFIX)
        kind: str | None = key
        config: str | None = None
        label: str
        if key.startswith(_USER_INTEGRATION_PREFIX) and suffix.isdigit():
            integration, person = others.get(int(suffix), (integrations.get(int(suffix)), ""))
            kind = str(integration.integration_type).lower() if integration else None
            if integration is None:
                label = translate("destination.somewhere_else", locale)
            else:
                config = str(integration.config or "{}")
                label = str(integration.name or integration.integration_type)
            if person:
                service = BUILTIN_DESTINATION_LABELS.get(str(kind), str(kind).replace("_", " ").title())
                label = translate("destination.of_person", locale, service=service, person=person)
        else:
            label = BUILTIN_DESTINATION_LABELS.get(key, key.replace("_", " ").title())
        brand = destination_brand(kind, config)
        labelled.append({**dest, "label": label, "kind": kind, "brand": brand, "url": links.get(key)})
    return labelled
