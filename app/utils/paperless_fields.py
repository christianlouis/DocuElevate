"""Field handover to Paperless-ngx (#1540): title, date, correspondent, document type and tags.

DocuElevate extracts these values; Paperless should not have to guess them again. They are sent with the
upload (``post_document`` accepts ``title``, ``created``, ``correspondent``, ``document_type`` and ``tags``).
Existing Paperless objects are matched by name, case-insensitively. Missing ones are created only where the
settings allow it: correspondents by default, document types and tags not, so a tidy Paperless is not flooded.
A lookup that fails never stops the upload; the document then arrives with the values that could be resolved.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from app.config import settings
from app.utils import network

logger = logging.getLogger(__name__)

_UNKNOWN = {"", "unknown", "none", "null", "n/a", "unbekannt", "nicht angegeben"}
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:_|$)")
_ENDPOINTS = {"correspondent": "correspondents", "document_type": "document_types", "tag": "tags"}
MAX_TAGS = 8

# These limits apply only to the optional extraction hints, never to delivery.
_LOOKUP_TIMEOUT = 3.0
_LOOKUP_SLOTS = threading.BoundedSemaphore(4)
_MAX_PAGES = 4
_PAGE_SIZE = 500
_MAX_PAGE_BYTES = 512 * 1024


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _reject_redirect(response: requests.Response, **kwargs: Any) -> None:
    # Even with allow_redirects=False, requests reads the entire redirect body to prepare Response.next.
    if response.is_redirect:
        response.close()
        raise requests.HTTPError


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

    @classmethod
    def original_names(
        cls, host: str, token: str, *, trusted: bool = False, deadline: float | None = None
    ) -> dict[str, list[str]]:
        """Read the three lists for extraction, preserving spelling. Only the operator's host is trusted.

        A missing key means that list failed. A complete list may be empty.
        A socket timeout cannot bound DNS or a slow trickle of bytes. Share one monotonic deadline
        across requests and keep a slot occupied until the daemon actually stops, even after a timeout.
        """
        stop = time.monotonic() + _LOOKUP_TIMEOUT
        if deadline is not None:
            stop = min(deadline, stop)
            _remaining(stop)
        lookup = cls(host, {"Authorization": f"Token {token}", "Accept-Encoding": "identity"})
        done: Future[None] = Future()
        completed: dict[str, list[str]] = {}
        lock = threading.Lock()
        slots = _LOOKUP_SLOTS

        def run() -> None:
            try:
                for kind, names in lookup._read_names(trusted, stop):
                    with lock:
                        _remaining(stop)
                        completed[kind] = names
                done.set_result(None)
            except Exception as exc:
                done.set_exception(exc)
            finally:
                slots.release()

        if not slots.acquire(blocking=False):
            raise TimeoutError
        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception:
            slots.release()
            raise
        try:
            done.result(timeout=_remaining(stop))
        except Exception as exc:
            # The daemon may still be reading. Published lists are final, but the dictionary can grow.
            with lock:
                snapshot = completed.copy()
            if not snapshot:
                raise
            logger.warning("Incomplete Paperless name lookup (%s)", type(exc).__name__)
            return snapshot
        return completed

    def _read_name_page(self, url: str, deadline: float) -> Any:
        with requests.get(
            url,
            headers=self.headers,
            timeout=_remaining(deadline),
            allow_redirects=False,
            hooks={"response": _reject_redirect},
            stream=True,
        ) as response:
            if response.status_code != 200:
                raise requests.HTTPError
            data = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                _remaining(deadline)
                if len(data) + len(chunk) > _MAX_PAGE_BYTES:
                    raise ValueError
                data.extend(chunk)
            return json.loads(data)

    def _read_names(self, trusted: bool, deadline: float) -> Iterator[tuple[str, list[str]]]:
        """Yield each list after its final page or the page limit; a list that fails part-way is left out."""
        # Check the same ASCII hostname requests will send, including for internationalised domains.
        host = (requests.Request("GET", self.host).prepare().url or "").rstrip("/")
        origin = urlsplit(host)
        if (
            origin.scheme not in ("http", "https")
            or not origin.hostname
            or origin.username is not None
            or "\\" in origin.netloc
            or origin.query
            or origin.fragment
        ):
            raise ValueError
        for kind, endpoint in _ENDPOINTS.items():
            values: list[str] = []
            url = f"{host}/api/{endpoint}/?page_size={_PAGE_SIZE}"
            for _ in range(_MAX_PAGES):
                _remaining(deadline)
                if not trusted and network.is_blocked_integration_host(origin.hostname):
                    raise ValueError
                try:
                    body = self._read_name_page(url, deadline)
                    items = body.get("results") if isinstance(body, dict) else body
                    if not isinstance(items, list) or len(items) > _PAGE_SIZE:
                        raise ValueError
                    for item in items:
                        if isinstance(item, dict) and isinstance(item.get("name"), str) and len(item["name"]) <= 100:
                            values.append(item["name"])
                    next_page = body.get("next") if isinstance(body, dict) else None
                    if next_page in (None, ""):
                        # Overlapping pages should not make one spelling appear more popular.
                        yield "tags" if kind == "tag" else kind, list(dict.fromkeys(values))
                        break
                    if not isinstance(next_page, str):
                        raise ValueError
                    url = urljoin(url, next_page)
                    page = urlsplit(url)
                    if page.scheme != origin.scheme or page.netloc.lower() != origin.netloc.lower():
                        raise ValueError
                except (
                    requests.HTTPError,
                    requests.exceptions.ContentDecodingError,
                    ValueError,
                    RecursionError,
                ) as exc:
                    logger.warning("Could not read Paperless name list (%s)", type(exc).__name__)
                    break
            else:
                # The page limit is our own cap, not a failure: a very large Paperless still offers its first names.
                yield "tags" if kind == "tag" else kind, list(dict.fromkeys(values))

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


NUMBER_SENT = "sent"
NUMBER_TAKEN = "taken"
NUMBER_FAILED = "failed"


def set_archive_number(
    host: str,
    headers: dict[str, str],
    document_id: int,
    number: int | None,
    previous: int | None = None,
    timeout: float = 30,
) -> str:
    """Write the number of the paper original into the archive serial number of a Paperless document (#1949).

    A number that somebody gave the document in Paperless stays. Only *previous*, the number DocuElevate sent before, is
    replaced. ``None`` as *number* takes it away.

    Returns:
        ``sent``, or ``taken`` when the document has another number or another document has this one.

    Raises:
        requests.RequestException: When Paperless does not answer or refuses for another reason.
    """
    url = f"{host.rstrip('/')}/api/documents/{document_id}/"
    response = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
    response.raise_for_status()
    document = response.json()
    present = document.get("archive_serial_number") if isinstance(document, dict) else None
    if present == number:
        return NUMBER_SENT
    if present is not None and present != previous:
        return NUMBER_TAKEN
    response = requests.patch(
        url, headers=headers, json={"archive_serial_number": number}, timeout=timeout, allow_redirects=False
    )
    if response.status_code == 400:  # the number has to be unique there, also among documents in its trash
        return NUMBER_TAKEN
    response.raise_for_status()
    return NUMBER_SENT
