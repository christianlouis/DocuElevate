"""Folder templates for destinations: ``/Posteingang/{Eingangsjahr}ff`` becomes ``/Posteingang/2027ff`` (#1599).

``{Bereich}`` (alias ``{area}``) is the document's own topic folder (#1609), "Sonstiges" when it has none.

``{Standardablage}`` (alias ``{default_tree}``) is the document's place in the recommended structure (#1617), a
relative path such as ``Privat/2026/Steuer``. A document without a place (simple structure) gets its document year.

A template is resolved when a file is delivered, so year folders switch on 1 January without anyone editing
the destination. Dates are taken in the instance time zone (``REMINDER_TIME_ZONE``, default Europe/Berlin):
a file received on 31 December 23:59 Berlin time still lands in that year's folder.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import settings
from app.utils.default_tree import path_for_record
from app.utils.filename_utils import sanitize_filename
from app.utils.metadata_prompt import filename_date
from app.utils.topic_folders import FALLBACK_TOPIC, topic_of

logger = logging.getLogger(__name__)

#: Config keys that hold a destination folder, per integration type.
FOLDER_KEYS: dict[str, str] = {
    "DROPBOX": "folder",
    "WEBDAV": "folder",
    "NEXTCLOUD": "folder",
    "FTP": "folder",
    "SFTP": "folder",
    "RCLONE": "folder",
    "ICLOUD": "folder",
    "S3": "folder_prefix",
    "ONEDRIVE": "folder_path",
    "SHAREPOINT": "folder_path",
    "BOX": "folder_path",
    "AZURE_STORAGE": "folder_prefix",
}

#: Placeholder name (German and English alias) -> canonical name.
PLACEHOLDERS: dict[str, str] = {
    "Eingangsjahr": "intake_year",
    "intake_year": "intake_year",
    "Dokumentjahr": "document_year",
    "document_year": "document_year",
    "Monat": "month",
    "month": "month",
    "Bereich": "area",
    "area": "area",
    "Standardablage": "default_tree",
    "default_tree": "default_tree",
}

_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")


class FolderTemplateError(ValueError):
    """A folder template names a placeholder that does not exist."""

    def __init__(self, unknown: list[str]) -> None:
        super().__init__(", ".join(unknown))
        self.unknown = unknown


def has_placeholders(folder: str | None) -> bool:
    """Return whether *folder* contains at least one ``{…}`` placeholder."""
    return bool(folder) and bool(_PLACEHOLDER_RE.search(str(folder)))


def unknown_placeholders(folder: str | None) -> list[str]:
    """Return the placeholders in *folder* that are not supported, in order of appearance."""
    if not folder:
        return []
    return [name for name in _PLACEHOLDER_RE.findall(str(folder)) if name not in PLACEHOLDERS]


def validate_folder_template(folder: str | None) -> None:
    """Raise :class:`FolderTemplateError` when *folder* uses an unknown placeholder or stray braces."""
    unknown = unknown_placeholders(folder)
    text = _PLACEHOLDER_RE.sub("", str(folder or ""))
    if "{" in text or "}" in text:
        unknown.append("{}")
    if unknown:
        raise FolderTemplateError(unknown)


def _zone() -> ZoneInfo | timezone:
    try:
        return ZoneInfo(settings.reminder_time_zone or "Europe/Berlin")
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown REMINDER_TIME_ZONE %r; folder templates use UTC", settings.reminder_time_zone)
        return timezone.utc


def _local(moment: datetime | None) -> datetime:
    value = moment or datetime.now(timezone.utc)
    if value.tzinfo is None:
        # Timestamps in the database are stored in UTC without a zone.
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_zone())


def _document_date(file_record: Any) -> date | None:
    """Return the document date of the stored AI file name, or None when it has no real date."""
    try:
        metadata = json.loads(getattr(file_record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    found = filename_date(str(metadata.get("filename") or ""))
    return date.fromisoformat(found) if found else None


def placeholder_values(file_record: Any | None, now: datetime | None = None, with_tree: bool = True) -> dict[str, str]:
    """Return the canonical placeholder values for *file_record* (intake time) or *now* without a record.

    ``with_tree=False`` skips the recommended-structure path, which reads the owner's language from the database.
    """
    intake = _local(getattr(file_record, "created_at", None) or now)
    document = _document_date(file_record) if file_record is not None else None
    return {
        "intake_year": f"{intake.year:04d}",
        "document_year": f"{(document or intake).year:04d}",
        "month": f"{intake.month:02d}",
        "area": topic_of(file_record) if file_record is not None else FALLBACK_TOPIC,
        "default_tree": (path_for_record(file_record) if with_tree and file_record is not None else None)
        or f"{(document or intake).year:04d}",
    }


def resolve_folder_template(template: str | None, file_record: Any | None, now: datetime | None = None) -> str:
    """Fill the placeholders of *template* for *file_record*; a folder without placeholders is returned as is.

    Every path segment that contains a placeholder is cleaned with ``sanitize_filename`` after filling it in,
    so a template can never produce ``..``, an extra separator or an absolute path.
    """
    if not template or not has_placeholders(template):
        return template or ""
    validate_folder_template(template)
    names = {PLACEHOLDERS[name] for name in _PLACEHOLDER_RE.findall(template)}
    values = placeholder_values(file_record, now, with_tree="default_tree" in names)

    def fill(segment: str) -> str:
        if not has_placeholders(segment):
            return segment
        if PLACEHOLDERS.get(segment[1:-1]) == "default_tree" and segment == "{" + segment[1:-1] + "}":
            # A path of several folders; default_tree.path_for already cleaned every part.
            return values["default_tree"]
        filled = _PLACEHOLDER_RE.sub(lambda m: values[PLACEHOLDERS[m.group(1)]], segment)
        return sanitize_filename(filled)

    return "/".join(fill(segment) for segment in template.split("/"))


def resolve_destination_config(itype: str, cfg: dict[str, Any], file_record: Any | None) -> dict[str, Any]:
    """Return *cfg* with its folder template filled in; unchanged when the type has no folder or no template."""
    key = FOLDER_KEYS.get(str(itype).upper())
    if not key or not has_placeholders(cfg.get(key)):
        return cfg
    resolved = dict(cfg)
    resolved[key] = resolve_folder_template(str(cfg[key]), file_record)
    return resolved
