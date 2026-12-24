"""The services a person can connect on the Integrations page, listed once.

To offer another service, add one ``CatalogEntry`` and its two texts ``integration_catalog.<key>`` (one sentence:
what is it, what happens there) and ``integration_catalog.<key>_need`` (what to have at hand). An entry may start
from an existing type with ``preset`` values for its settings, so a service that takes its documents by mail needs no
type of its own.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.config import settings
from app.models import IntegrationDirection, IntegrationType
from app.utils.box_client import box_configured
from app.utils.receipt_inbox import PROGRAMS

#: Order of the groups in the filter; the texts are ``integration_catalog.group_<name>``.
GROUPS = ("intake", "cloud", "server", "accounting", "apps")


@dataclass(frozen=True)
class CatalogEntry:
    """One service. ``label`` is a brand name; without it the text ``integration_catalog.<key>_label`` is used."""

    key: str
    integration_type: str
    group: str
    icon: str
    label: str | None = None
    direction: str = IntegrationDirection.DESTINATION
    #: Words people search for that appear neither in the name nor in the sentence.
    keywords: str = ""
    preset: Mapping[str, Any] = field(default_factory=dict)
    #: Services that work alike share their texts; ``{name}`` in them stands for the label.
    text_key: str = ""


_SOURCE = IntegrationDirection.SOURCE

CATALOG: tuple[CatalogEntry, ...] = (
    CatalogEntry("imap", IntegrationType.IMAP, "intake", "fas fa-inbox text-blue-500", direction=_SOURCE,
                 keywords="mail e-mail email gmail outlook gmx web.de imap"),
    CatalogEntry("watch_folder", IntegrationType.WATCH_FOLDER, "intake", "fas fa-folder-open text-yellow-500",
                 direction=_SOURCE,
                 keywords="scanner scan dropbox google drive onedrive nextcloud webdav s3 nas folder ordner"),
    CatalogEntry("webhook", IntegrationType.WEBHOOK, "intake", "fas fa-code text-purple-500", direction=_SOURCE,
                 keywords="api webhook script curl zapier n8n"),
    CatalogEntry("dropbox", IntegrationType.DROPBOX, "cloud", "fab fa-dropbox text-blue-600", "Dropbox"),
    CatalogEntry("google_drive", IntegrationType.GOOGLE_DRIVE, "cloud", "fab fa-google-drive text-green-600",
                 "Google Drive", keywords="gdrive google workspace"),
    CatalogEntry("onedrive", IntegrationType.ONEDRIVE, "cloud", "fab fa-microsoft text-blue-500", "OneDrive",
                 keywords="microsoft 365 office"),
    CatalogEntry("box", IntegrationType.BOX, "cloud", "fas fa-box text-blue-600", "Box", keywords="box.com"),
    CatalogEntry("s3", IntegrationType.S3, "cloud", "fab fa-aws text-orange-500", "Amazon S3",
                 keywords="aws bucket minio hetzner wasabi backblaze object storage"),
    CatalogEntry("azure_storage", IntegrationType.AZURE_STORAGE, "cloud", "fas fa-database text-blue-500",
                 "Azure Storage", keywords="microsoft blob container object storage"),
    CatalogEntry("nextcloud", IntegrationType.NEXTCLOUD, "server", "fas fa-cloud text-blue-500", "Nextcloud",
                 keywords="owncloud"),
    CatalogEntry("webdav", IntegrationType.WEBDAV, "server", "fas fa-globe text-gray-500", "WebDAV",
                 keywords="owncloud nas synology qnap"),
    CatalogEntry("sftp", IntegrationType.SFTP, "server", "fas fa-server text-green-600", "SFTP",
                 keywords="ssh nas synology qnap"),
    CatalogEntry("ftp", IntegrationType.FTP, "server", "fas fa-server text-gray-600", "FTP", keywords="ftps nas"),
    CatalogEntry("paperless", IntegrationType.PAPERLESS, "apps", "fas fa-leaf text-green-600", "Paperless-ngx",
                 keywords="paperless ngx dms"),
    CatalogEntry("notion", IntegrationType.NOTION, "apps", "fas fa-book text-gray-700 dark:text-gray-300", "Notion"),
    CatalogEntry("email", IntegrationType.EMAIL, "apps", "fas fa-paper-plane text-indigo-500",
                 keywords="mail e-mail email lexware wiso steuer-box buchhaltung accounting"),
    CatalogEntry("outgoing_webhook", IntegrationType.OUTGOING_WEBHOOK, "apps", "fas fa-bolt text-purple-500",
                 keywords="api webhook n8n zapier make http"),
    CatalogEntry("vector_database", IntegrationType.VECTOR_DATABASE, "apps", "fas fa-database text-purple-500",
                 keywords="qdrant vector rag ai ki"),
    # Tax and accounting programs take receipts by mail. A new one is added in ``receipt_inbox.PROGRAMS``.
    *(
        CatalogEntry(f"receipts_{program.key}", IntegrationType.EMAIL, "accounting", "fas fa-receipt text-indigo-500",
                     program.label, keywords="mail beleg belege buchhaltung steuer receipt accounting tax",
                     preset={"receipt_inbox": True, "receipt_program": program.key}, text_key="receipts")
        for program in PROGRAMS
    ),
)  # fmt: skip


def catalog_for_page(translate: Callable[[str], str]) -> list[dict[str, Any]]:
    """Return the services in the language of the page, sorted by group and then as listed.

    The document search needs an index and Box an app, both set up by the operator. Without them they are left out.
    """
    missing = set()
    if not settings.vector_index_enabled:
        missing.add(IntegrationType.VECTOR_DATABASE)
    if not box_configured():
        missing.add(IntegrationType.BOX)
    entries = [entry for entry in CATALOG if entry.integration_type not in missing]

    def text(entry: CatalogEntry, suffix: str = "") -> str:
        found = translate(f"integration_catalog.{entry.text_key or entry.key}{suffix}")
        return found.replace("{name}", entry.label or "")

    return [
        {
            "key": entry.key,
            "type": entry.integration_type,
            "direction": entry.direction,
            "group": entry.group,
            "icon": entry.icon,
            "label": entry.label or text(entry, "_label"),
            "text": text(entry),
            "need": text(entry, "_need"),
            "keywords": entry.keywords,
            "preset": dict(entry.preset),
        }
        for entry in sorted(entries, key=lambda entry: GROUPS.index(entry.group))
    ]
