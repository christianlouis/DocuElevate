"""Say in plain words where a person's documents are stored (#1598).

A destination becomes a short line such as "Dropbox › Julia › 2026" with a link where the provider has a stable
web address. Folders whose name depends on the document (topic, month, document year) are left out, because the
line describes the destination and not one document.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy.orm import Session

from app.models import IntegrationDirection, IntegrationType, UserIntegration
from app.utils.borrowed_credentials import lender_name
from app.utils.destination_rules import takes_tribe_mail
from app.utils.folder_template import (
    FOLDER_KEYS,
    PLACEHOLDERS,
    has_placeholders,
    resolve_folder_template,
)
from app.utils.project_delivery import everyday_destinations
from app.utils.tribe_scope import in_shared_tribe

SEPARATOR = " › "

#: Names people know. A search index (VECTOR_DATABASE) is missing on purpose: nobody looks for a document there.
PROVIDER_NAMES: dict[str, str] = {
    IntegrationType.DROPBOX: "Dropbox",
    IntegrationType.GOOGLE_DRIVE: "Google Drive",
    IntegrationType.ONEDRIVE: "OneDrive",
    IntegrationType.SHAREPOINT: "SharePoint",
    IntegrationType.BOX: "Box",
    IntegrationType.S3: "Amazon S3",
    IntegrationType.AZURE_STORAGE: "Azure Storage",
    IntegrationType.NEXTCLOUD: "Nextcloud",
    IntegrationType.WEBDAV: "WebDAV",
    IntegrationType.FTP: "FTP",
    IntegrationType.SFTP: "SFTP",
    IntegrationType.ICLOUD: "iCloud Drive",
    IntegrationType.RCLONE: "Rclone",
    IntegrationType.PAPERLESS: "Paperless",
    IntegrationType.NOTION: "Notion",
    IntegrationType.EMAIL: "E-Mail",
    IntegrationType.OUTGOING_WEBHOOK: "Webhook",
}

#: The folder the upload uses when the config names none (``_upload_dropbox``).
DEFAULT_FOLDERS = {IntegrationType.DROPBOX: "/DocuElevate"}

_PLACEHOLDER_NAME = re.compile(r"\{([^{}]*)\}")


@dataclass(frozen=True)
class DocumentPlace:
    """One destination, ready to show.

    Attributes:
        provider: Name of the service, for example "Dropbox".
        label: Provider and folder in one line, for example "Dropbox › Julia".
        url: Web address of the folder, or ``None`` when there is none that works for this person.
        borrowed: The folder is in someone else's account.
        lender: Display name of that person, if known.
        paused: Deliveries to this destination are paused.
        takes_tribe_mail: Documents that come through the Tribe may arrive here (#1146).
    """

    provider: str
    label: str
    url: str | None = None
    borrowed: bool = False
    lender: str | None = None
    paused: bool = False
    takes_tribe_mail: bool = True


def _fixed_segments(folder: str, now: datetime | None) -> list[str]:
    """Return the path segments that are the same for every document received now."""
    segments: list[str] = []
    for raw in folder.replace("\\", "/").split("/"):
        segment = raw.strip()
        if not segment:
            continue
        if has_placeholders(segment):
            names = {PLACEHOLDERS.get(name) for name in _PLACEHOLDER_NAME.findall(segment)}
            if names != {"intake_year"}:
                break
            segment = resolve_folder_template(segment, None, now)
        segments.append(segment)
    return segments


def _host(address: Any) -> str:
    """Return only the host of an address, so that a user name or password in a URL is never shown."""
    text = str(address or "").strip()
    try:
        return urlsplit(text if "://" in text else f"//{text}").hostname or ""
    except ValueError:
        return ""


def describe_destination(
    integration_type: str, config: dict[str, Any] | None, *, borrowed: bool = False, now: datetime | None = None
) -> tuple[str, str | None]:
    """Return the line and the web address for a destination.

    Args:
        integration_type: One of :class:`~app.models.IntegrationType`.
        config: The non-sensitive settings of the destination.
        borrowed: The destination uses someone else's account. Its folder then has another path in the reader's
            own account, so no link is returned.
        now: Point in time for ``{Eingangsjahr}``; the current time by default.
    """
    cfg = config or {}
    itype = str(integration_type).upper()
    folder = str(cfg.get(FOLDER_KEYS.get(itype, "")) or DEFAULT_FOLDERS.get(itype, ""))
    segments = _fixed_segments(folder, now)
    url: str | None = None

    if itype == IntegrationType.DROPBOX:
        url = "https://www.dropbox.com/home" + "".join(f"/{quote(segment, safe='')}" for segment in segments)
    elif itype == IntegrationType.GOOGLE_DRIVE:
        folder_id = str(cfg.get("folder_id") or "")
        if re.fullmatch(r"[A-Za-z0-9_-]+", folder_id):
            url = f"https://drive.google.com/drive/folders/{folder_id}"
    elif itype == IntegrationType.S3:
        segments.insert(0, str(cfg.get("bucket") or ""))
    elif itype == IntegrationType.AZURE_STORAGE:
        segments.insert(0, str(cfg.get("container") or ""))
    elif itype == IntegrationType.SHAREPOINT:
        segments.insert(0, str(cfg.get("document_library") or "Documents"))
    elif itype in (IntegrationType.WEBDAV, IntegrationType.NEXTCLOUD, IntegrationType.OUTGOING_WEBHOOK):
        segments.insert(0, _host(cfg.get("url")))
    elif itype in (IntegrationType.FTP, IntegrationType.SFTP, IntegrationType.PAPERLESS):
        segments.insert(0, _host(cfg.get("host") or cfg.get("url")))
    elif itype == IntegrationType.EMAIL:
        segments = [str(cfg.get("recipient") or "")]

    label = SEPARATOR.join([PROVIDER_NAMES.get(itype, itype.title()), *(segment for segment in segments if segment)])
    return label, None if borrowed else url


def places_for(db: Session, owner_id: str | None) -> list[DocumentPlace]:
    """Return where the documents of *owner_id* are delivered; destinations that are switched off are left out.

    A folder that only gets copies for certain projects is left out too: new documents are not filed there.
    """
    if not owner_id:
        return []
    rows = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.is_active.is_(True),
            UserIntegration.integration_type.in_(PROVIDER_NAMES),
            everyday_destinations(),
        )
        .order_by(UserIntegration.id)
        .all()
    )
    in_tribe = in_shared_tribe(db, owner_id)
    places: list[DocumentPlace] = []
    for row in rows:
        try:
            config = json.loads(str(row.config or "{}"))
        except ValueError:
            config = {}
        # Whoever may edit the destination does not matter here: the folder is in the lender's account either way.
        borrowed = bool(row.credentials_owner_id) and row.credentials_owner_id != owner_id
        label, url = describe_destination(
            str(row.integration_type), config if isinstance(config, dict) else {}, borrowed=borrowed
        )
        places.append(
            DocumentPlace(
                provider=PROVIDER_NAMES[str(row.integration_type)],
                label=label,
                url=url,
                borrowed=borrowed,
                lender=lender_name(db, row) if borrowed else None,
                paused=row.paused_at is not None,
                # Only worth a line for somebody who shares a Tribe with others.
                takes_tribe_mail=not in_tribe or takes_tribe_mail(config),
            )
        )
    return places
