"""Count how often the new interface had to give way to the classic one, per release (#1760).

Only a release, a kind and the name of a template are kept: no account, address or document.
"""

import logging
from dataclasses import dataclass, field

import redis

from app.config import settings

logger = logging.getLogger(__name__)

KEY = "docuelevate:ui-fallbacks"
KEEP_SECONDS = 180 * 24 * 60 * 60

RENDER = "render"
"""A new page failed on the server; the visitor got the classic page."""

RESCUE = "rescue"
"""A new page did not start in the browser; the visitor got the page with the way back."""


@dataclass
class ReleaseFallbacks:
    """What happened in one release: failed pages by template, and views of the rescue page."""

    version: str
    rescues: int = 0
    pages: dict[str, int] = field(default_factory=dict)


def _client() -> redis.Redis:
    return redis.Redis.from_url(
        settings.redis_url, decode_responses=True, socket_connect_timeout=0.5, socket_timeout=0.5
    )


def count_fallback(kind: str, page: str = "") -> None:
    """Add one to the counter of this release. Never raises: counting must not break the way back."""
    try:
        client = _client()
        client.hincrby(KEY, f"{settings.version}|{kind}|{page}", 1)
        client.expire(KEY, KEEP_SECONDS)
    except Exception:  # noqa: BLE001 - see above
        logger.warning("Could not count a fallback of the new interface")


def recent_fallbacks(releases: int = 5) -> list[ReleaseFallbacks] | None:
    """Return the newest *releases* with a fallback, this release always first; ``None`` without Redis."""
    try:
        stored = _client().hgetall(KEY)
    except Exception:  # noqa: BLE001 - the status page must open without Redis
        return None
    found = {settings.version: ReleaseFallbacks(settings.version)}
    for name, count in stored.items():  # type: ignore[union-attr]
        version, kind, page = name.split("|", 2)
        entry = found.setdefault(version, ReleaseFallbacks(version))
        if kind == RESCUE:
            entry.rescues += int(count)
        else:
            entry.pages[page] = int(count)
    current = found.pop(settings.version)
    return [current, *sorted(found.values(), key=lambda one: _order(one.version), reverse=True)[: releases - 1]]


def _order(version: str) -> list[int]:
    return [int(part) if part.isdigit() else -1 for part in version.split(".")]
