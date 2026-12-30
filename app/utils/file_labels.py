"""Readable labels for the document list: recognised title, type, sender and tags."""

from __future__ import annotations

import json
from typing import Any

_UNKNOWN = {"", "unknown", "unbekannt", "n/a", "none"}


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return None if value.lower() in _UNKNOWN else value


def _tags(value: Any) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        return []
    return [tag for tag in (_clean(item) for item in value) if tag][:4]


def document_list_labels(record: Any) -> dict[str, Any]:
    """Return title, type, sender and tags for one document, falling back to the original file name."""
    try:
        meta = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    suggested = _clean(meta.get("filename"))
    title = _clean(getattr(record, "document_title", None)) or suggested or record.original_filename
    return {
        "title": title,
        "type": _clean(meta.get("document_type")),
        "sender": _clean(meta.get("absender")) or _clean(meta.get("correspondent")),
        "tags": _tags(meta.get("tags")),
        "summary": _clean(meta.get("summary")),
        "signature": getattr(record, "signature_level", None),
    }
