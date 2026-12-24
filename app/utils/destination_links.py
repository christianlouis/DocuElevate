"""Links to a delivered document at its storage destination.

After a successful upload, the destination often tells us (or lets us derive)
where the stored copy can be opened: a Google Drive ``webViewLink``, a OneDrive
``webUrl``, a Paperless document page, and so on.  These helpers turn an upload
result into such a link and persist it per file and destination, so the file
detail views can offer "open in Dropbox"-style links.

Links never grant access by themselves: they point at the user's own account
at the provider, which asks them to sign in if needed.  No public share links
are created.
"""

import logging
import re
from typing import Any
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

from app.database import SessionLocal
from app.models import FileDestinationLink, IntegrationType

logger = logging.getLogger(__name__)

MAX_LINK_LENGTH = 2048

_NEXTCLOUD_DAV_RE = re.compile(r"^(?P<base>.*?)/remote\.php/(?:dav/files/[^/]+|webdav)(?P<path>/.*)?$")


def safe_link(url: Any) -> str | None:
    """Return *url* if it is an absolute http(s) URL of sane length, else None."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url or len(url) > MAX_LINK_LENGTH:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


def _strip_userinfo(url: str) -> str:
    """Remove any ``user:password@`` part so credentials never end up in a stored link."""
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    host = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def _dropbox_link(result: dict[str, Any]) -> str | None:
    path = result.get("dropbox_path")
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    folder, _, name = path.rpartition("/")
    return f"https://www.dropbox.com/home{quote(folder)}?preview={quote(name)}"


def _s3_link(cfg: dict[str, Any], result: dict[str, Any]) -> str | None:
    # Only AWS has a known web console; S3-compatible services differ per vendor.
    if cfg.get("endpoint_url"):
        return None
    bucket, key = result.get("s3_bucket"), result.get("s3_key")
    if not bucket or not key:
        return None
    region = cfg.get("region") or "us-east-1"
    return (
        f"https://s3.console.aws.amazon.com/s3/object/{quote(str(bucket))}"
        f"?region={quote(str(region))}&prefix={quote(str(key))}"
    )


def _paperless_link(result: dict[str, Any]) -> str | None:
    host, doc_id = result.get("paperless_host"), result.get("paperless_document_id")
    if not host or doc_id is None:
        return None
    return f"{str(host).rstrip('/')}/documents/{quote(str(doc_id))}/details"


def _webdav_link(itype: str, result: dict[str, Any]) -> str | None:
    dest = result.get("webdav_url")
    if not isinstance(dest, str):
        return None
    dest = _strip_userinfo(dest)
    if itype == IntegrationType.NEXTCLOUD:
        match = _NEXTCLOUD_DAV_RE.match(dest)
        if match:
            # Open the containing folder in the Nextcloud Files app.
            folder = (match.group("path") or "/").rsplit("/", 1)[0] or "/"
            return f"{match.group('base')}/apps/files/?dir={quote(folder)}"
    return dest


def build_destination_link(itype: str, cfg: dict[str, Any], result: Any) -> str | None:
    """Derive a link to the stored document from an upload handler's result.

    Args:
        itype: The ``IntegrationType`` of the destination.
        cfg: The integration's non-sensitive config.
        result: The dict the upload handler returned.

    Returns:
        A safe http(s) URL, or None when the destination has no useful link
        (FTP, SFTP, email, …) or the result lacks the needed data.
    """
    if not isinstance(result, dict) or result.get("status") != "Completed":
        return None
    link: Any = None
    if itype == IntegrationType.GOOGLE_DRIVE:
        link = result.get("web_link")
    elif itype in (IntegrationType.ONEDRIVE, IntegrationType.SHAREPOINT, IntegrationType.BOX):
        link = result.get("web_url")
    elif itype == IntegrationType.NOTION:
        link = result.get("notion_url")
    elif itype == IntegrationType.DROPBOX:
        link = _dropbox_link(result)
    elif itype == IntegrationType.S3:
        link = _s3_link(cfg, result)
    elif itype == IntegrationType.PAPERLESS:
        link = _paperless_link(result)
    elif itype in (IntegrationType.WEBDAV, IntegrationType.NEXTCLOUD):
        link = _webdav_link(itype, result)
    return safe_link(link)


def record_destination_link(file_id: int | None, destination: str, url: str | None) -> None:
    """Store (or replace) the link for *file_id* at *destination*.

    Failures are logged and swallowed: a missing link must never fail an upload
    that already succeeded.
    """
    url = safe_link(url)
    if file_id is None or not url:
        return
    try:
        with SessionLocal() as db:
            row = db.query(FileDestinationLink).filter_by(file_id=file_id, destination=destination).first()
            if row is None:
                db.add(FileDestinationLink(file_id=file_id, destination=destination, url=url))
            else:
                row.url = url
            db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("Could not store destination link for file %s at %s", file_id, destination, exc_info=True)
