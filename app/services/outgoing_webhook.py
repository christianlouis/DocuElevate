"""Webhook destination (#1558): what is sent, when it is sent, and the log of the calls.

Two routes lead here. A person's own webhook is a normal destination: it runs through
:func:`app.tasks.upload_to_user_integration.upload_to_user_integration` with its rules, pauses and retries. A webhook
of a Tribe belongs to nobody's filing; it has its own task and its own step name, so that a failure never becomes a
question to the member whose document it was.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import mimetypes
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    DocumentFact,
    DocumentRecipient,
    FileProcessingStep,
    FileRecord,
    IntegrationDirection,
    IntegrationType,
    OutgoingWebhookCall,
    SharedLink,
    TribeMembership,
    UserIntegration,
    UserProfile,
)
from app.utils.delivery_status import destination_key
from app.utils.destination_rules import LEVEL_LIMITS, blocking_rule, parse_config
from app.utils.encryption import decrypt_value
from app.utils.features import feature_enabled
from app.utils.network import is_private_ip, resolve_allowed_address
from app.utils.outgoing_webhook import (
    DEFAULT_LINK_DAYS,
    EVENT_DISTRIBUTED,
    MAX_FILE_BYTES,
    PAYLOAD_VERSION,
    SAMPLE_PDF,
    PayloadError,
    WebhookRequest,
    build_request,
    event_id,
    is_tribe_webhook,
    sample_context,
    with_level_limit,
)
from app.utils.project_delivery import tribe_webhooks
from app.utils.protection import LEVEL_E, agent_view
from app.utils.webhook import send_pinned_request

logger = logging.getLogger(__name__)

#: ``error_message`` of a pending step that waits until the other destinations are done.
WAITING_MARKER = "waiting_for_destinations"
#: The dispatcher queues extra copies right after its own step; give them a moment to show up.
GRACE = timedelta(seconds=60)
#: A document whose other destinations never finish is reported after this time, with what is known by then.
MAX_WAIT = timedelta(hours=24)
#: When no dispatcher ran since the delivery started to wait, none is coming after this time.
LATE_DISPATCH = timedelta(minutes=10)
KEEP_CALLS = timedelta(days=90)
#: Most documents one resend queues.
MAX_RESEND = 500
MAX_RESEND_HOURS = 24 * 7

DELIVERED, FAILED, GIVEN_UP = "delivered", "failed", "given_up"
_STATES = {"success": "delivered", "skipped": "skipped", "failure": "failed"}
_EXCERPT_BYTES = 300


class WebhookCallError(RuntimeError):
    """The receiver did not accept the call.

    ``answered`` is its HTTP status, None when no answer came. ``response`` is what the pause logic for
    destinations reads; no connection counts there as "unreachable".
    """

    def __init__(self, message: str, answered: int | None = None, *, unreachable: bool = False) -> None:
        super().__init__(message)
        self.answered = answered
        self.response = SimpleNamespace(status_code=503 if unreachable else answered)


# ---------------------------------------------------------------------------
# One call
# ---------------------------------------------------------------------------


def send_request(request: WebhookRequest) -> tuple[int, str]:
    """Send *request* and return the status and the beginning of the answer.

    Raises:
        WebhookCallError: When the receiver is not allowed, not reachable or answers with anything but 2xx.
    """
    parts = urlsplit(request.url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    address = resolve_allowed_address(host, port) if host else None
    if address is None:
        raise WebhookCallError(f"The host {host} cannot be resolved or is on a private network")
    try:
        status, raw = send_pinned_request(
            request.method, parts, address, request.body, request.headers, excerpt_bytes=_EXCERPT_BYTES
        )
    except (OSError, http.client.HTTPException) as exc:
        # Only the kind of error: the text could repeat headers or the address with its secrets.
        raise WebhookCallError(f"No connection to {host} ({type(exc).__name__})", unreachable=True) from exc
    if not 200 <= status < 300:
        raise WebhookCallError(f"The receiver answered with HTTP {status}", status)
    return status, raw.decode("utf-8", errors="replace")


def _log_call(
    db: Session,
    integration: UserIntegration,
    file_id: int | None,
    request: WebhookRequest | None,
    event: str,
    *,
    status: str,
    attempt: int,
    started: float,
    http_status: int | None,
    error: str | None,
    test: bool = False,
) -> None:
    """Write one line of the log. A problem here never changes the result of the call."""
    try:
        db.add(
            OutgoingWebhookCall(
                integration_id=integration.id,
                owner_id=integration.owner_id,
                file_id=file_id,
                delivery_id=request.delivery_id if request else "",
                event=event,
                status=status,
                attempt=attempt,
                response_status=http_status,
                error=error[:300] if error else None,
                duration_ms=int((time.monotonic() - started) * 1000),
                is_test=test,
            )
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("Could not log a webhook call (%s)", type(exc).__name__)


def credentials_of(integration: UserIntegration) -> dict[str, Any]:
    """Return the decrypted secrets of a webhook destination."""
    raw = decrypt_value(str(integration.credentials)) if integration.credentials else None
    data = json.loads(raw) if raw else {}
    return data if isinstance(data, dict) else {}


def deliver(
    file_path: str,
    cfg: dict[str, Any],
    credentials: dict[str, Any],
    *,
    file_id: int | None,
    integration_id: int,
    attempt: int = 1,
    last: bool = False,
) -> dict[str, Any]:
    """Call the webhook for one document. The caller has checked rules and owner; this checks the level once more.

    Raises:
        WebhookCallError: When the receiver did not accept the call; worth repeating.
        PayloadError: When the payload cannot be built; repeating changes nothing.
    """
    from app.database import SessionLocal

    cfg = with_level_limit(cfg)
    started = time.monotonic()
    with SessionLocal() as db:
        integration = db.get(UserIntegration, integration_id)
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first() if file_id is not None else None
        if integration is None or record is None:
            raise PayloadError("The document or the webhook no longer exists")
        if cfg.get("max_protection_level") not in LEVEL_LIMITS or blocking_rule(cfg, record) is not None:
            raise PayloadError("The document is above the protection level of this webhook")
        request: WebhookRequest | None = None
        try:
            content = _read_file(file_path) if cfg.get("file_mode") in ("base64", "multipart") else None
            context = build_context(db, record, integration, cfg, file_path, content)
            # Building the payload is done; no transaction stays open while the receiver takes its time.
            db.commit()
            request = build_request(cfg, credentials, context, content)
            http_status, _answer = send_request(request)
        except (PayloadError, WebhookCallError) as exc:
            _log_call(
                db,
                integration,
                file_id,
                request,
                cfg["event"],
                status=GIVEN_UP if last or isinstance(exc, PayloadError) else FAILED,
                attempt=attempt,
                started=started,
                http_status=getattr(exc, "answered", None),
                error=str(exc),
            )
            raise
        _log_call(
            db,
            integration,
            file_id,
            request,
            cfg["event"],
            status=DELIVERED,
            attempt=attempt,
            started=started,
            http_status=http_status,
            error=None,
        )
    return {"status": "Completed", "delivery_id": request.delivery_id}


def _read_file(file_path: str) -> bytes:
    size = os.path.getsize(file_path)
    if size > MAX_FILE_BYTES:
        raise PayloadError(f"The document is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB; send a link instead")
    with open(file_path, "rb") as handle:
        return handle.read()


def send_test(
    cfg: dict[str, Any], credentials: dict[str, Any], db: Session, integration: UserIntegration | None = None
) -> dict[str, Any]:
    """Call the webhook with the sample document and say what came back. Never raises for a refused call."""
    started = time.monotonic()
    request = build_request(
        cfg, credentials, sample_context(cfg), SAMPLE_PDF if cfg["file_mode"] == "multipart" else None, test=True
    )
    status: int | None = None
    error: str | None = None
    answer = ""
    try:
        status, answer = send_request(request)
    except WebhookCallError as exc:
        error, status = str(exc), exc.answered
    if integration is not None:
        _log_call(
            db,
            integration,
            None,
            request,
            cfg["event"],
            status=GIVEN_UP if error else DELIVERED,
            attempt=1,
            started=started,
            http_status=status,
            error=error,
            test=True,
        )
    if answer and is_private_ip(urlsplit(cfg["url"]).hostname or ""):
        answer = ""  # What a service in the operator's own network answers is nobody else's business.
    return {"success": error is None, "message": error or f"HTTP {status}", "status": status, "answer": answer}


# ---------------------------------------------------------------------------
# The payload
# ---------------------------------------------------------------------------


def _base_url() -> str:
    from app.mcp_remote import public_base_url

    return public_base_url() or ""


def _persons(db: Session, record: FileRecord) -> list[str]:
    rows = (
        db.query(UserProfile.display_name)
        .join(DocumentRecipient, DocumentRecipient.user_id == UserProfile.user_id)
        .filter(DocumentRecipient.file_id == record.id)
        .order_by(DocumentRecipient.id)
        .limit(20)
    )
    return [str(name) for (name,) in rows if name]


def _deadlines(db: Session, record: FileRecord) -> list[dict[str, Any]]:
    facts = (
        db.query(DocumentFact)
        .filter(DocumentFact.file_id == record.id, DocumentFact.status == "open")
        .order_by(DocumentFact.due_date, DocumentFact.id)
        .limit(20)
    )
    return [
        {
            "kind": fact.kind,
            "label": fact.label,
            "due_date": fact.due_date.isoformat() if fact.due_date else None,
            "amount": f"{fact.amount_cents / 100:.2f}" if fact.amount_cents is not None else None,
            "currency": fact.currency,
        }
        for fact in facts
    ]


def _link(db: Session, record: FileRecord, integration: UserIntegration, days: int) -> str | None:
    """Return a download link that ends by itself.

    It belongs to the owner of the document, who sees it among their links and can end it. A person who only gets a
    copy of someone else's document therefore gets no link.
    """
    tribe = is_tribe_webhook(parse_config(integration.config))
    base = _base_url()
    if not base or not feature_enabled("sharing") or not record.owner_id or record.protection_level == LEVEL_E:
        return None
    if not tribe and record.owner_id != integration.owner_id:
        return None
    from app.api.shared_links import _generate_token

    now = datetime.now(timezone.utc).replace(microsecond=0)
    label = f"Webhook: {integration.name}"[:255]
    # A repeated call uses the same link again instead of adding one per attempt.
    link = (
        db.query(SharedLink)
        .filter(
            SharedLink.file_id == record.id,
            SharedLink.owner_id == record.owner_id,
            SharedLink.label == label,
            SharedLink.is_active.is_(True),
            SharedLink.password_hash.is_(None),
            SharedLink.max_views.is_(None),
            SharedLink.expires_at > now + timedelta(days=days) - timedelta(days=1),
            SharedLink.expires_at <= now + timedelta(days=days),
        )
        .first()
    )
    if link is None:
        link = SharedLink(
            token=_generate_token(),
            file_id=record.id,
            owner_id=record.owner_id,
            label=label,
            expires_at=now + timedelta(days=days),
            view_count=0,
        )
        db.add(link)
        db.flush()
    return f"{base}/api/share/{link.token}/download"


def build_context(
    db: Session,
    record: FileRecord,
    integration: UserIntegration,
    cfg: dict[str, Any],
    file_path: str,
    content: bytes | None = None,
) -> dict[str, Any]:
    """Return everything a template can use for *record*. Text and file are only in here when they are released."""
    from app.utils.topic_folders import topic_of

    view = agent_view(record, str(cfg["max_protection_level"]))
    if not view:
        raise PayloadError("The document must not leave DocuElevate")
    tribe = is_tribe_webhook(cfg)
    # Somebody who only got a copy does not learn who else did.
    insider = tribe or record.owner_id == integration.owner_id
    name = os.path.basename(file_path)
    mode = cfg.get("file_mode")
    base = _base_url()
    event = str(cfg["event"])
    return {
        "version": PAYLOAD_VERSION,
        "id": event_id(int(integration.id), int(record.id), event),
        "event": event,
        "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "document": {
            "id": int(record.id),
            "title": view["title"],
            "date": view["date"],
            "received": view["received"],
            "sender": view["sender"],
            "recipient": view["recipient"],
            "persons": _persons(db, record) if insider else [],
            "type": view["type"],
            "topic": topic_of(record),
            "protection_level": view["protection_level"],
            "amounts": view["amounts"],
            "reference": view["reference"],
            "tags": view["tags"],
            "summary": view.get("summary"),
            "url": f"{base}/files/{record.id}" if base else None,
            "text": (record.ocr_text or "") if cfg.get("include_text") else None,
        },
        "deadlines": _deadlines(db, record) if insider else [],
        "destinations": [
            {"name": item.name, "type": item.type, "status": item.status}
            for item in destination_states(db, record, integration)
        ],
        "file": {
            "name": name,
            "content_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
            "size": os.path.getsize(file_path),
            "url": _link(db, record, integration, int(cfg.get("link_days") or DEFAULT_LINK_DAYS))
            if mode == "link"
            else None,
            "base64": base64.b64encode(content).decode() if mode == "base64" and content is not None else None,
        },
    }


# ---------------------------------------------------------------------------
# document.distributed: waiting for the other destinations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DestinationState:
    """One other destination of the document as the webhook reports it."""

    name: str | None
    type: str
    status: str  # "delivered", "skipped", "failed" or "waiting"
    final: bool


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _retry_time() -> timedelta:
    """How long after a failure the next automatic attempt may still come."""
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    delays = upload_to_user_integration._effective_retry_delays()
    return timedelta(seconds=1.25 * max(delays, default=0) + 120)


def destination_states(db: Session, record: FileRecord, integration: UserIntegration) -> list[DestinationState]:
    """Return the state of the other destinations of this document, as far as the webhook's owner may know them.

    A webhook of a Tribe gets kind and state only: the names are the member's own.
    """
    cfg = parse_config(integration.config)
    tribe = is_tribe_webhook(cfg)
    relevant_owner = record.owner_id if tribe else integration.owner_id
    steps: dict[str, dict[str, FileProcessingStep]] = {}
    for step in db.query(FileProcessingStep).filter(FileProcessingStep.file_id == record.id):
        key = destination_key(str(step.step_name))
        if key:
            steps.setdefault(key, {})["upload" if step.step_name.startswith("upload_to_") else "queue"] = step
    prefix = "user_integration_"
    ids = [int(key.removeprefix(prefix)) for key in steps if key.removeprefix(prefix).isdecimal()]
    own = {int(row.id): row for row in db.query(UserIntegration).filter(UserIntegration.id.in_(ids))} if ids else {}

    now = datetime.now(timezone.utc)
    retry_time = _retry_time()
    result = []
    for key in sorted(steps):
        if key.startswith(prefix):
            row = own.get(int(key.removeprefix(prefix))) if key.removeprefix(prefix).isdecimal() else None
            if row is None or row.owner_id != relevant_owner or row.id == integration.id:
                continue
            if (
                row.integration_type == IntegrationType.OUTGOING_WEBHOOK
                and parse_config(row.config).get("event") == EVENT_DISTRIBUTED
            ):
                continue  # It waits for the others as well; two of them would wait for each other.
            name, kind = str(row.name), str(row.integration_type)
        elif record.owner_id == relevant_owner:
            name, kind = key.replace("_", " ").title(), key.upper()
        else:
            continue
        status, final = _state_of(steps[key].get("upload"), steps[key].get("queue"), now, retry_time)
        result.append(DestinationState(None if tribe else name, kind, status, final))
    return result


def _state_of(
    upload: FileProcessingStep | None, queue: FileProcessingStep | None, now: datetime, retry_time: timedelta
) -> tuple[str, bool]:
    """Return ``(state, final)`` of one destination from its two steps."""
    if upload is None:
        # Handed over but not started, unless even the hand-over failed.
        return ("failed", True) if queue is not None and queue.status == "failure" else ("waiting", False)
    done = _utc(upload.completed_at)
    queued = _utc(queue.started_at) if queue is not None else None
    if done is not None and queued is not None and done < queued:
        return "waiting", False  # The result of an earlier round.
    state = _STATES.get(str(upload.status))
    if state is None:
        return "waiting", False
    return state, state != "failed" or done is None or now - done > retry_time


def step_name_of(integration: UserIntegration) -> str:
    """Return the name of the step that records the delivery to this webhook."""
    if is_tribe_webhook(parse_config(integration.config)):
        return f"tribe_webhook_{integration.id}"
    return f"upload_to_user_integration_{integration.id}"


def waits_for_others(integration_type: str | None, cfg: dict[str, Any]) -> bool:
    """Return whether this destination is called only when all others are finished."""
    return integration_type == IntegrationType.OUTGOING_WEBHOOK and cfg.get("event") == EVENT_DISTRIBUTED


def mark_waiting(db: Session, file_id: int, step_name: str) -> None:
    """Let the delivery wait until the other destinations are finished. Commits."""
    step = db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=step_name).first()
    if step is None:
        step = FileProcessingStep(file_id=file_id, step_name=step_name)
        db.add(step)
    step.status = "pending"
    step.started_at = datetime.now(timezone.utc)
    step.completed_at = None
    step.error_message = WAITING_MARKER
    db.commit()


def is_ready(db: Session, record: FileRecord, integration: UserIntegration, since: datetime) -> bool:
    """Return whether every other destination is finished for a delivery that waits since *since*."""
    now = datetime.now(timezone.utc)
    since = _utc(since) or now
    if now - since > MAX_WAIT:
        return True
    if now - since < GRACE:
        return False
    # The dispatcher has to be through as well: before that, not every destination has a step yet.
    dispatchers = (
        db.query(FileProcessingStep)
        .filter(
            FileProcessingStep.file_id == record.id,
            FileProcessingStep.step_name.in_(("send_to_user_destinations", "send_to_all_destinations")),
        )
        .all()
    )
    if any(step.status in ("in_progress", "pending") for step in dispatchers):
        return False
    if not any((_utc(step.completed_at) or since) >= since for step in dispatchers) and now - since < LATE_DISPATCH:
        return False
    return all(item.final for item in destination_states(db, record, integration))


# ---------------------------------------------------------------------------
# Webhooks of a Tribe
# ---------------------------------------------------------------------------


def tribe_refusal(db: Session, integration: UserIntegration, record: FileRecord | None) -> str | None:
    """Return why a webhook of a Tribe must not get *record*, or None when it may.

    Asked when the call is queued and again right before it is sent. Private documents, documents that wait for
    their recipient and documents of another Tribe never go out here.
    """
    cfg = with_level_limit(parse_config(integration.config))
    if not integration.is_active or integration.direction != IntegrationDirection.DESTINATION:
        return "inactive"
    if not is_tribe_webhook(cfg) or record is None or not record.owner_id:
        return "not_in_tribe"
    if record.tribe_id != cfg.get("tribe_id") or record.is_private or record.assignment_pending:
        return "not_in_tribe"
    admin = db.query(TribeMembership.id).filter(
        TribeMembership.tribe_id == cfg["tribe_id"],
        TribeMembership.user_id == integration.owner_id,
        TribeMembership.role == "admin",
    )
    if admin.first() is None:
        return "no_admin"
    return blocking_rule(cfg, record)


def active_tribe_webhooks(db: Session, tribe_id: str | None) -> list[UserIntegration]:
    """Return the active webhooks of one Tribe."""
    if not tribe_id:
        return []
    rows = (
        db.query(UserIntegration)
        .filter(
            tribe_webhooks(),
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.is_active.is_(True),
        )
        .order_by(UserIntegration.id)
    )
    return [row for row in rows if parse_config(row.config).get("tribe_id") == tribe_id]


def queue_tribe_webhooks(file_id: int | None) -> int:
    """Queue the webhooks of the Tribe *file_id* belongs to; never raises."""
    from app.database import SessionLocal
    from app.tasks.outgoing_webhook import send_tribe_webhook

    if not file_id:
        return 0
    try:
        queued = 0
        with SessionLocal() as db:
            record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
            hooks = active_tribe_webhooks(db, str(record.tribe_id)) if record is not None else []
            for hook in hooks:
                if tribe_refusal(db, hook, record) is not None:
                    continue
                if waits_for_others(str(hook.integration_type), parse_config(hook.config)):
                    mark_waiting(db, file_id, step_name_of(hook))
                else:
                    send_tribe_webhook.delay(hook.id, file_id)
                queued += 1
        return queued
    except Exception as exc:  # noqa: BLE001 - the member's own delivery does not depend on it
        logger.warning("Could not queue Tribe webhooks for file_id=%s (%s)", file_id, type(exc).__name__)
        return 0


def tribe_webhook_notes(db: Session, tribe_ids: Iterable[str]) -> dict[str, list[dict[str, str]]]:
    """Return name and host of the active webhooks per Tribe, so that every member sees where documents go."""
    result: dict[str, list[dict[str, str]]] = {tribe_id: [] for tribe_id in tribe_ids}
    if not result:
        return result
    rows = db.query(UserIntegration).filter(tribe_webhooks(), UserIntegration.is_active.is_(True))
    for row in rows.order_by(UserIntegration.id):
        cfg = with_level_limit(parse_config(row.config))
        if cfg.get("tribe_id") in result:
            result[cfg["tribe_id"]].append(
                {
                    "name": str(row.name),
                    "host": urlsplit(str(cfg.get("url") or "")).hostname or "",
                    "max_protection_level": str(cfg["max_protection_level"]),
                }
            )
    return result


# ---------------------------------------------------------------------------
# Log and resend
# ---------------------------------------------------------------------------


def recent_calls(db: Session, integration_id: int, limit: int) -> list[dict[str, Any]]:
    """Return the latest calls of a webhook, newest first."""
    rows = (
        db.query(OutgoingWebhookCall)
        .filter(OutgoingWebhookCall.integration_id == integration_id)
        .order_by(OutgoingWebhookCall.id.desc())
        .limit(limit)
    )
    return [
        {
            "id": row.id,
            "file_id": row.file_id,
            "delivery_id": row.delivery_id,
            "event": row.event,
            "status": row.status,
            "attempt": row.attempt,
            "response_status": row.response_status,
            "error": row.error,
            "duration_ms": row.duration_ms,
            "is_test": row.is_test,
            "created_at": created.isoformat() if (created := _utc(row.created_at)) else None,
        }
        for row in rows
    ]


def resend_candidates(db: Session, integration_id: int, hours: int, only_failed: bool) -> list[int]:
    """Return the documents this webhook was called for in the last *hours* hours, newest first."""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    latest = (
        db.query(func.max(OutgoingWebhookCall.id))
        .filter(
            OutgoingWebhookCall.integration_id == integration_id,
            OutgoingWebhookCall.is_test.is_(False),
            OutgoingWebhookCall.file_id.is_not(None),
            OutgoingWebhookCall.created_at >= since,
        )
        .group_by(OutgoingWebhookCall.file_id)
    )
    query = (
        db.query(OutgoingWebhookCall.file_id)
        .join(FileRecord, FileRecord.id == OutgoingWebhookCall.file_id)
        .filter(OutgoingWebhookCall.id.in_(latest))
    )
    if only_failed:
        # "failed" still has an automatic attempt ahead.
        query = query.filter(OutgoingWebhookCall.status == GIVEN_UP)
    return [int(file_id) for (file_id,) in query.order_by(OutgoingWebhookCall.id.desc())]


def queue_again(db: Session, integration: UserIntegration, file_ids: list[int]) -> int:
    """Queue the calls for *file_ids* once more. The worker checks every rule again."""
    from app.tasks.outgoing_webhook import send_tribe_webhook
    from app.tasks.upload_to_user_integration import upload_to_user_integration
    from app.utils.receipt_inbox import delivery_path_of

    tribe = is_tribe_webhook(parse_config(integration.config))
    queued = 0
    for record in db.query(FileRecord).filter(FileRecord.id.in_(file_ids)).order_by(FileRecord.id):
        path = delivery_path_of(record)
        if not path:
            continue
        if tribe:
            send_tribe_webhook.delay(integration.id, record.id)
        else:
            upload_to_user_integration.delay(path, integration.id, record.id)
        queued += 1
    return queued
