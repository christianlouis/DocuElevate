"""Extra endpoints for webhook destinations (#1558): templates, preview, log, resend and signing key.

Creating, changing and testing a webhook goes through :mod:`app.api.integrations` like every other destination.
"""

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.integrations import CurrentOwner, DbSession, _decode_credentials, _encode_credentials, webhook_error
from app.models import FileRecord, IntegrationType, UserIntegration
from app.services.outgoing_webhook import MAX_RESEND, MAX_RESEND_HOURS, queue_again, recent_calls, resend_candidates
from app.utils.borrowed_credentials import is_borrowed_for
from app.utils.i18n import detect_language, translate
from app.utils.outgoing_webhook import (
    KEY_OVERLAP,
    PRESETS,
    WebhookConfigError,
    clean_config,
    render,
    rotate_signing_key,
    sample_context,
)
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/integrations", tags=["integrations"])


class PreviewBody(BaseModel):
    """The settings in the form, saved or not."""

    config: dict[str, Any]


class ResendBody(BaseModel):
    """Call a webhook again for the documents of the last hours."""

    hours: int = Field(default=24, ge=1, le=MAX_RESEND_HOURS, description="Documents called for in the last N hours")
    only_failed: bool = Field(default=False, description="Only documents whose last call was given up")
    apply: bool = Field(default=False, description="False only counts; True queues the calls")


def _own_webhook(db: Session, integration_id: int, owner_id: str) -> UserIntegration:
    """Return an own webhook destination, or raise 404."""
    row = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.id == integration_id,
            UserIntegration.owner_id == owner_id,
            UserIntegration.integration_type == IntegrationType.OUTGOING_WEBHOOK,
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    return row


@router.get("/webhook/presets", summary="Ready-made payloads for a webhook destination")
def list_presets(request: Request, owner_id: CurrentOwner) -> list[dict[str, Any]]:
    """Return ready-made settings and the sample payload that shows every field."""
    locale = detect_language(request)
    return [{**preset, "label": translate(f"outgoing_webhook.preset_{preset['key']}", locale)} for preset in PRESETS]


@router.post("/webhook/preview", summary="Fill a webhook's payload with the sample document")
def preview(request: Request, body: PreviewBody, owner_id: CurrentOwner) -> dict[str, Any]:
    """Return the payload these settings give for the sample document. Nothing is sent or stored."""
    try:
        config = clean_config(body.config)
    except WebhookConfigError as exc:
        raise webhook_error(exc, detect_language(request)) from exc
    text = render(config["template"], sample_context(config))
    if config["content_type"] == "application/json":
        text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
    return {"content_type": config["content_type"], "body": text, "with_file": config["file_mode"] == "multipart"}


@router.get("/{integration_id}/calls", summary="Latest calls of a webhook")
def list_calls(
    integration_id: int,
    request: Request,
    db: DbSession,
    owner_id: CurrentOwner,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[dict[str, Any]]:
    """Return the latest calls, newest first, with the title of those documents the caller may see."""
    _own_webhook(db, integration_id, owner_id)
    calls = recent_calls(db, integration_id, limit)
    ids = {call["file_id"] for call in calls if call["file_id"]}
    rows = apply_owner_filter(db.query(FileRecord), request).filter(FileRecord.id.in_(ids)).all() if ids else []
    titles = {int(row.id): row.document_title or row.original_filename for row in rows}
    return [{**call, "title": titles.get(call["file_id"])} for call in calls]


@router.post("/{integration_id}/resend", summary="Call a webhook again for recent documents")
def resend(integration_id: int, body: ResendBody, db: DbSession, owner_id: CurrentOwner) -> dict[str, Any]:
    """Count or queue the documents this webhook was called for in the last hours, at most ``MAX_RESEND`` at once.

    The receiver sees the same ``X-DocuElevate-Event-Id`` as before and a new ``X-DocuElevate-Delivery``.
    """
    integration = _own_webhook(db, integration_id, owner_id)
    if not integration.is_active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The webhook is switched off")
    candidates = resend_candidates(db, integration_id, body.hours, body.only_failed)
    queued = queue_again(db, integration, candidates[:MAX_RESEND]) if body.apply else 0
    if queued:
        logger.info("User %s queued %d repeated calls of webhook %d", owner_id, queued, integration_id)
    return {"documents": len(candidates), "queued": queued, "slice": MAX_RESEND, "dry_run": not body.apply}


@router.post("/{integration_id}/signing-key", summary="Replace the signing key of a webhook")
def replace_signing_key(integration_id: int, request: Request, db: DbSession, owner_id: CurrentOwner) -> dict[str, Any]:
    """Return a new signing key, once. The previous one signs along for 24 hours, so that no call is refused."""
    integration = _own_webhook(db, integration_id, owner_id)
    if is_borrowed_for(db, integration, owner_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=translate("integrations.borrowed_locked", detect_language(request)),
        )
    secrets = rotate_signing_key(_decode_credentials(str(integration.credentials or "")) or {"headers": {}})
    integration.credentials = _encode_credentials(secrets)
    db.commit()
    logger.info("User %s replaced the signing key of webhook %d", owner_id, integration_id)
    return {"signing_key": secrets["signing_key"], "overlap_hours": int(KEY_OVERLAP.total_seconds() // 3600)}
