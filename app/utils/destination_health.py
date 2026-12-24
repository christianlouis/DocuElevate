"""Destination health: pause a personal destination that cannot accept documents (#1346).

A destination that is full, whose credentials stopped working, or that cannot be
reached would otherwise make every queued document burn its retries and end up
failed. Instead the first such error pauses the destination:

* deliveries to a paused destination are kept as ``pending`` (deferred), not failed,
  and do not use up the per-document retry budget;
* the owner gets one notification when the destination pauses and one when it
  recovers;
* a periodic probe sends the oldest deferred document; when that works the
  destination resumes and the other deferred documents are sent automatically.

The pause state lives on the ``user_integrations`` row, so every worker and API
replica sees the same state. Pause and resume are conditional UPDATEs, so only
one process wins each transition and sends its notification.
"""

from __future__ import annotations

import logging
import socket
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models import FileProcessingStep, FileRecord, UserIntegration

logger = logging.getLogger(__name__)

REASON_QUOTA = "quota"
REASON_AUTH = "auth"
REASON_UNREACHABLE = "unreachable"

#: Prefix stored in ``FileProcessingStep.error_message`` of a deferred delivery.
DEFERRED_MARKER = "destination_paused:"

_QUOTA_HINTS = (
    "insufficient_space",
    "insufficient storage",
    "storagequotaexceeded",
    "quotaexceeded",
    "quota exceeded",
    "quota_exceeded",
    "disk quota",
    "no space left",
    "over_quota",
    "storage_limit_exceeded",
    "mailbox full",
    "(552,",
)
_AUTH_HINTS = (
    "invalid_grant",
    "expired_access_token",
    "invalid_access_token",
    "unauthorized",
    "403 forbidden",
    "authentication failed",
    "authenticationfailed",
    "invalidaccesskeyid",
    "signaturedoesnotmatch",
    "invalid credentials",
    "token has been expired or revoked",
    "(535,",
)
_UNREACHABLE_HINTS = (
    "connection refused",
    "name or service not known",
    "temporary failure in name resolution",
    "failed to establish a new connection",
    "max retries exceeded",
    "connection reset",
    "network is unreachable",
    "no route to host",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway",
)


def classify_destination_error(exc: BaseException) -> str | None:
    """Return why a destination cannot accept documents, or ``None`` for a per-document error.

    Only errors that will hit every document the same way pause a destination:
    storage full, rejected credentials, or the destination being unreachable.
    Anything else (a rejected file, a bad name) stays a normal per-document failure.
    """
    import requests

    from app.utils.sftp_client import HostKeyError

    if isinstance(exc, HostKeyError):
        return REASON_AUTH  # Every document would stop there until a person confirms the server.
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 507:
        return REASON_QUOTA
    if status in (401, 403):
        return REASON_AUTH
    if status in (502, 503, 504):
        return REASON_UNREACHABLE

    text = f"{type(exc).__name__} {exc}".lower()
    if any(hint in text for hint in _QUOTA_HINTS):
        return REASON_QUOTA
    if any(hint in text for hint in _AUTH_HINTS):
        return REASON_AUTH
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout, socket.timeout)):
        return REASON_UNREACHABLE
    if isinstance(exc, (ConnectionError, TimeoutError, socket.gaierror)):
        return REASON_UNREACHABLE
    if any(hint in text for hint in _UNREACHABLE_HINTS):
        return REASON_UNREACHABLE
    return None


def pause_destination(db: Session, integration_id: int, reason: str, detail: str) -> bool:
    """Pause *integration_id*. Returns True only for the caller that actually paused it."""
    result = db.execute(
        update(UserIntegration)
        .where(UserIntegration.id == integration_id, UserIntegration.paused_at.is_(None))
        .values(paused_at=datetime.now(timezone.utc), paused_reason=reason, last_error=detail[:500])
    )
    db.commit()
    return bool(getattr(result, "rowcount", 0))


def resume_destination(db: Session, integration_id: int) -> bool:
    """Resume *integration_id*. Returns True only for the caller that actually resumed it."""
    result = db.execute(
        update(UserIntegration)
        .where(UserIntegration.id == integration_id, UserIntegration.paused_at.is_not(None))
        .values(paused_at=None, paused_reason=None, last_error=None)
    )
    db.commit()
    return bool(getattr(result, "rowcount", 0))


def mark_delivery_deferred(db: Session, file_id: int | None, integration_id: int, reason: str) -> None:
    """Keep the delivery step as ``pending`` with a marker so recovery can find it."""
    if file_id is None:
        return
    step_name = f"upload_to_user_integration_{integration_id}"
    step = db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=step_name).first()
    if step is None:
        step = FileProcessingStep(file_id=file_id, step_name=step_name, status="pending")
        db.add(step)
    step.status = "pending"
    step.completed_at = None
    step.error_message = f"{DEFERRED_MARKER}{reason}"
    db.commit()


def deferred_deliveries(db: Session, integration_id: int, limit: int | None = None) -> list[tuple[int, str]]:
    """Return ``(file_id, processed_path)`` of deliveries waiting for *integration_id*, oldest first."""
    step_name = f"upload_to_user_integration_{integration_id}"
    query = (
        db.query(FileRecord.id, FileRecord.processed_file_path)
        .join(FileProcessingStep, FileProcessingStep.file_id == FileRecord.id)
        .filter(
            FileProcessingStep.step_name == step_name,
            FileProcessingStep.status == "pending",
            FileProcessingStep.error_message.like(f"{DEFERRED_MARKER}%"),
            FileRecord.processed_file_path.is_not(None),
        )
        .order_by(FileProcessingStep.updated_at.asc(), FileRecord.id.asc())
    )
    if limit is not None:
        query = query.limit(limit)
    return [(file_id, path) for file_id, path in query.all()]


_REASON_TEXT = {
    REASON_QUOTA: "the destination is full",
    REASON_AUTH: "the destination rejected its credentials",
    REASON_UNREACHABLE: "the destination cannot be reached",
}


def notify_paused(name: str, integration_type: str, reason: str) -> None:
    """Send one notification for a newly paused destination."""
    from app.utils.notification import send_notification

    send_notification(
        title=f"Destination paused: {name}",
        message=(
            f"DocuElevate paused deliveries to {integration_type} '{name}' because "
            f"{_REASON_TEXT.get(reason, reason)}. Documents wait and are sent automatically once it works again. "
            "Check the destination on the integrations page."
        ),
        notification_type="warning",
        tags=["destination", "paused", reason],
    )


def notify_resumed(name: str, integration_type: str, pending: int) -> None:
    """Send one notification for a recovered destination."""
    from app.utils.notification import send_notification

    send_notification(
        title=f"Destination working again: {name}",
        message=f"Deliveries to {integration_type} '{name}' resumed. {pending} waiting document(s) are being sent.",
        notification_type="success",
        tags=["destination", "resumed"],
    )
