"""Shared free-space guard for the work directory, used by every intake path (#1348).

When free space on ``settings.workdir`` drops below ``WORKDIR_MIN_FREE_MB``
DocuElevate stops *accepting* new documents: uploads answer with a retryable
503, watch folders skip their scan cycle and IMAP defers downloads. Files that
were already accepted keep processing, so the backlog can drain and free the
space again. Intake resumes by itself once space is back.

The pause state is kept in Redis so that one notification is sent when intake
pauses and one when it resumes, no matter how many workers or requests notice.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, status

from app.config import settings

logger = logging.getLogger(__name__)

DEFAULT_MIN_FREE_MB = 5120
INTAKE_RETRY_AFTER_SECONDS = 300
_PAUSE_STATE_KEY = "docuelevate:workdir:intake_paused"


@dataclass(frozen=True)
class WorkdirCapacity:
    """Free space on the work directory and whether intake is allowed."""

    free_bytes: int | None
    total_bytes: int | None
    min_free_bytes: int

    @property
    def ok(self) -> bool:
        """True when new documents may be accepted."""
        return self.free_bytes is not None and self.free_bytes >= self.min_free_bytes

    def as_dict(self) -> dict[str, object]:
        """Serialisable view for health endpoints and the status dashboard."""
        return {
            "status": "ok" if self.ok else "intake_paused",
            "free_bytes": self.free_bytes,
            "total_bytes": self.total_bytes,
            "min_free_bytes": self.min_free_bytes,
        }


def min_free_bytes() -> int:
    """Return the configured free-space threshold in bytes."""
    value = getattr(settings, "workdir_min_free_mb", DEFAULT_MIN_FREE_MB)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        value = DEFAULT_MIN_FREE_MB
    return value * 1024 * 1024


def workdir_capacity(path: str | None = None) -> WorkdirCapacity:
    """Measure free space on *path* (default: the work directory)."""
    threshold = min_free_bytes()
    try:
        usage = shutil.disk_usage(path or settings.workdir)
    except OSError as exc:
        # Unknown free space blocks intake, like the IMAP downloader always did.
        logger.warning("Could not read free space of the work directory: %s", type(exc).__name__)
        return WorkdirCapacity(free_bytes=None, total_bytes=None, min_free_bytes=threshold)
    return WorkdirCapacity(free_bytes=usage.free, total_bytes=usage.total, min_free_bytes=threshold)


def _redis() -> Any:
    from app.utils.cache import _get_redis

    return _get_redis()


def _record_transition(capacity: WorkdirCapacity) -> None:
    """Send one notification per pause and one per recovery across all processes."""
    client = _redis()
    if client is None:
        return
    try:
        if capacity.ok:
            if client.delete(_PAUSE_STATE_KEY):
                logger.info("Work directory has enough free space again; intake resumed")
                _notify(paused=False, capacity=capacity)
        elif client.set(_PAUSE_STATE_KEY, "1", nx=True):
            logger.warning(
                "Work directory free space below %d MB; new intake paused", capacity.min_free_bytes // (1024 * 1024)
            )
            _notify(paused=True, capacity=capacity)
    except Exception as exc:  # noqa: BLE001 - the guard itself must never fail intake
        logger.debug("Could not record intake pause state: %s", type(exc).__name__)


def _notify(*, paused: bool, capacity: WorkdirCapacity) -> None:
    from app.utils.notification import send_notification

    free_mb = (capacity.free_bytes or 0) // (1024 * 1024)
    min_mb = capacity.min_free_bytes // (1024 * 1024)
    if paused:
        send_notification(
            title="DocuElevate intake paused: work directory almost full",
            message=(
                f"Only {free_mb} MB are free on the work directory (minimum {min_mb} MB). "
                "New uploads, watch folders and mail intake are paused; documents already accepted "
                "keep processing. Intake resumes by itself once space is available."
            ),
            notification_type="warning",
            tags=["workdir", "capacity", "warning"],
        )
    else:
        send_notification(
            title="DocuElevate intake resumed",
            message=f"The work directory has {free_mb} MB free again. New documents are accepted.",
            notification_type="success",
            tags=["workdir", "capacity", "success"],
        )


def intake_allowed(path: str | None = None) -> bool:
    """Return True when new documents may be written to the work directory.

    Use this in background intake (watch folders, IMAP). It also records the
    pause/resume transition so the owner is notified once.
    """
    capacity = workdir_capacity(path)
    _record_transition(capacity)
    return capacity.ok


def ensure_intake_capacity(path: str | None = None) -> None:
    """Raise a retryable 503 when the work directory is too full to accept a document.

    Use this at the start of every HTTP intake endpoint, before anything is written.
    """
    capacity = workdir_capacity(path)
    if capacity.free_bytes is None:
        # Unknown free space: let the write itself fail with its own error
        # rather than reject every upload with a misleading "low storage".
        return
    _record_transition(capacity)
    if capacity.ok:
        return
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Document intake is paused because the server is low on storage. Please retry later.",
        headers={"Retry-After": str(INTAKE_RETRY_AFTER_SECONDS)},
    )
