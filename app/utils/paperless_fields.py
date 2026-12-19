"""Field handover to Paperless-ngx (#1540): title, date, correspondent, document type and tags.

DocuElevate extracts these values; Paperless should not have to guess them again. They are sent with the
upload (``post_document`` accepts ``title``, ``created``, ``correspondent``, ``document_type`` and ``tags``).
Existing Paperless objects are matched by name, case-insensitively. Missing ones are created only where the
settings allow it: correspondents by default, document types and tags not, so a tidy Paperless is not flooded.
A lookup that fails never stops the upload; the document then arrives with the values that could be resolved.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

import requests

from app.config import settings

logger = logging.getLogger(__name__)

_UNKNOWN = {"", "unknown", "none", "null", "n/a", "unbekannt", "nicht angegeben"}
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:_|$)")
_ENDPOINTS = {"correspondent": "correspondents", "document_type": "document_types", "tag": "tags"}
MAX_TAGS = 8


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return None if text.lower() in _UNKNOWN else text[:128]


def document_date(metadata: dict[str, Any]) -> str | None:
    """Return the document date (``YYYY-MM-DD``) from the suggested filename or an explicit ``date``."""
    for candidate in (metadata.get("date"), metadata.get("filename")):
        if isinstance(candidate, str):
            match = _DATE_PREFIX.match(candidate.strip())
            if match:
                return match.group(1)
    return None


def build_handover(metadata: dict[str, Any], fallback_title: str) -> dict[str, Any]:
    """Pick the values to hand over from the stored metadata sidecar. Empty values are left out."""
    raw_tags = metadata.get("tags")
    tags = [tag for tag in (_clean(item) for item in raw_tags) if tag] if isinstance(raw_tags, list) else []
    return {
        "title": _clean(metadata.get("title")) or fallback_title,
        "created": document_date(metadata),
        "correspondent": _clean(metadata.get("correspondent")),
        "document_type": _clean(metadata.get("document_type")),
        "tags": list(dict.fromkeys(tags))[:MAX_TAGS],
    }


@dataclass
class HandoverResult:
    """What goes into the upload form and what was left out (shown in the delivery step note)."""

    data: dict[str, Any]
    skipped: list[str] = field(default_factory=list)

    @property
    def note(self) -> str:
        """Short text for the delivery step, empty when nothing was skipped."""
        return f"not in Paperless, left out: {', '.join(self.skipped)}" if self.skipped else ""


class PaperlessLookup:
    """Name to id lookups against one Paperless host. Each list is fetched once per instance."""

    def __init__(self, host: str, headers: dict[str, str], timeout: float = 30) -> None:
        self.host = host.rstrip("/")
        self.headers = headers
        self.timeout = timeout
        self._cache: dict[str, dict[str, int]] = {}

    def _load(self, kind: str) -> dict[str, int]:
        if kind in self._cache:
            return self._cache[kind]
        found: dict[str, int] = {}
        url: str | None = f"{self.host}/api/{_ENDPOINTS[kind]}/?page_size=500"
        pages = 0
        while url and pages < 20:
            response = requests.get(url, headers=self.headers, timeout=self.timeout)
            response.raise_for_status()
            body = response.json()
            results = body.get("results", []) if isinstance(body, dict) else body
            for item in results:
                if isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("id"), int):
                    found.setdefault(item["name"].casefold(), item["id"])
            url = body.get("next") if isinstance(body, dict) else None
            pages += 1
        self._cache[kind] = found
        return found

    def resolve(self, kind: str, name: str, create: bool) -> int | None:
        """Return the id of the object called ``name``; create it when allowed. ``None`` when it does not exist."""
        known = self._load(kind)
        key = name.casefold()
        if key in known:
            return known[key]
        if not create:
            return None
        response = requests.post(
            f"{self.host}/api/{_ENDPOINTS[kind]}/", headers=self.headers, json={"name": name}, timeout=self.timeout
        )
        response.raise_for_status()
        created = response.json()
        if isinstance(created, dict) and isinstance(created.get("id"), int):
            known[key] = created["id"]
            return created["id"]
        return None


def _flag(cfg: dict[str, Any] | None, key: str, default: bool) -> bool:
    if cfg is not None and key in cfg:
        return bool(cfg[key])
    return bool(getattr(settings, f"paperless_{key}", default))


def resolve_handover(
    handover: dict[str, Any], lookup: PaperlessLookup, cfg: dict[str, Any] | None = None
) -> HandoverResult:
    """Turn the picked values into upload form data and list what Paperless does not know.

    ``cfg`` is a per-user integration config; its ``create_correspondents``, ``create_document_types`` and
    ``create_tags`` override the global settings. A failing lookup leaves that value out.
    """
    data: dict[str, Any] = {"title": handover["title"]}
    skipped: list[str] = []
    if handover.get("created"):
        data["created"] = handover["created"]
    plan = (
        ("correspondent", "correspondent", _flag(cfg, "create_correspondents", True)),
        ("document_type", "document_type", _flag(cfg, "create_document_types", False)),
    )
    for kind, key, create in plan:
        name = handover.get(key)
        if not name:
            continue
        try:
            object_id = lookup.resolve(kind, name, create)
        except requests.RequestException as exc:
            logger.warning("Paperless lookup for %s failed (%s)", kind, type(exc).__name__)
            continue
        if object_id is None:
            skipped.append(f"{kind.replace('_', ' ')} '{name}'")
        else:
            data[key] = object_id
    tag_ids: list[int] = []
    for name in handover.get("tags") or []:
        try:
            tag_id = lookup.resolve("tag", name, _flag(cfg, "create_tags", False))
        except requests.RequestException as exc:
            logger.warning("Paperless lookup for tags failed (%s)", type(exc).__name__)
            break
        if tag_id is None:
            skipped.append(f"tag '{name}'")
        else:
            tag_ids.append(tag_id)
    if tag_ids:
        data["tags"] = tag_ids
    return HandoverResult(data=data, skipped=skipped)
