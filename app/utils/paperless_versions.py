"""Deliver a complete rescan to Paperless-ngx 3.x as a new version of the document it replaces (#1736).

Paperless-ngx 3 keeps several file versions of one document. Its checksum search only knows the first file of
a document, so a version that arrived has to be looked up on the document itself. Checked against 3.6.3.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Collection
from typing import Any, BinaryIO

import requests

from app.database import SessionLocal
from app.models import FileDestinationLink, FileRecord, UserProfile
from app.utils.i18n import translate

logger = logging.getLogger(__name__)

_TIMEOUT = 30
#: 2.x does not know the address (404, or 405 behind some proxies); 403 is a missing right on the document.
_NOT_POSSIBLE = {403, 404, 405}


def rescan_target(file_id: int | None, integration_id: int | None, host: str) -> tuple[int, str] | None:
    """Return the Paperless document that holds the replaced scan, and the version label in the owner's language.

    Only files of the same owner count, and only a delivery through the same destination to the same host.
    """
    if file_id is None or integration_id is None:
        return None
    with SessionLocal() as db:
        owner_id = db.query(FileRecord.owner_id).filter(FileRecord.id == file_id).scalar()
        if not owner_id:
            return None
        links = (
            db.query(FileDestinationLink.url)
            .join(FileRecord, FileRecord.id == FileDestinationLink.file_id)
            .filter(
                FileRecord.superseded_by_id == file_id,
                FileRecord.owner_id == owner_id,
                FileDestinationLink.destination == f"user_integration_{integration_id}",
            )
            .order_by(FileRecord.superseded_at.desc(), FileRecord.id.desc())
            .all()
        )
        locale = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).scalar()
    pattern = re.compile(rf"{re.escape(host.rstrip('/'))}/documents/(\d+)(?:/|$)")
    for (url,) in links:
        match = pattern.match(url)
        if match:
            return int(match.group(1)), translate("paperless.rescan_version_label", locale)
    return None


def _document(host: str, headers: dict[str, str], document_id: int) -> dict[str, Any] | None:
    """Return the Paperless document, or ``None`` when it is gone, off limits or has no versions (2.x)."""
    response = requests.get(f"{host}/api/documents/{document_id}/", headers=headers, timeout=_TIMEOUT)
    if response.status_code in _NOT_POSSIBLE:
        return None
    response.raise_for_status()
    data = response.json()
    return data if isinstance(data, dict) and isinstance(data.get("versions"), list) else None


def _holds(document: dict[str, Any] | None, checksums: Collection[str]) -> bool:
    versions = document["versions"] if document else []
    return any(str(version.get("checksum") or "").lower() in checksums for version in versions)


def send_version(
    host: str,
    headers: dict[str, str],
    document_id: int,
    label: str,
    upload: tuple[str, BinaryIO, str],
    checksums: Collection[str],
    timeout: tuple[float, float],
    delays: Collection[float],
) -> str | None:
    """Add the file to *document_id* as a version.

    Returns:
        The id of the Paperless task to wait for, an empty string when the version is already there, or ``None``
        when a version is not possible and the file has to go out as a normal new document.
    """
    document = _document(host, headers, document_id)
    if document is None:
        return None
    if _holds(document, checksums):
        return ""
    try:
        response = requests.post(
            f"{host}/api/documents/{document_id}/update_version/",
            headers=headers,
            files={"document": upload},
            data={"version_label": label},
            timeout=timeout,
        )
    except requests.exceptions.ReadTimeout:
        # Paperless may still have taken the file. A retry looks again before it sends anything.
        for delay in delays:
            time.sleep(delay)
            if _holds(_document(host, headers, document_id), checksums):
                return ""
        raise
    if response.status_code in _NOT_POSSIBLE:
        return None
    response.raise_for_status()
    return response.text.strip().strip("\"'")


def update_fields(host: str, headers: dict[str, str], document_id: int, data: dict[str, Any]) -> None:
    """Give the document the details read from the complete scan. Tags are added, none is taken away."""
    fields = {key: data[key] for key in ("title", "created", "correspondent", "document_type") if data.get(key)}
    if data.get("tags"):
        document = _document(host, headers, document_id) or {}
        fields["tags"] = sorted({int(tag) for tag in [*document.get("tags", []), *data["tags"]]})
    if not fields:
        return
    response = requests.patch(f"{host}/api/documents/{document_id}/", headers=headers, json=fields, timeout=_TIMEOUT)
    response.raise_for_status()
