"""Data for the admin page of one account (#1407).

The page shows numbers about an account, never document contents: no titles, file names, OCR text or metadata,
so a document's ``is_private`` flag needs no exception here. Integration configs and credentials, session tokens
and API token hashes are never returned either.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from app.models import (
    ApiToken,
    AuditLog,
    FileProcessingStep,
    FileRecord,
    LocalUser,
    TribeMembership,
    UserImapAccount,
    UserIntegration,
    UserProfile,
    UserSession,
)
from app.services import passkeys, second_factor

logger = logging.getLogger(__name__)

#: How far back the usage numbers go.
USAGE_PERIOD_DAYS = 30
#: Most audit entries shown.
AUDIT_LIMIT = 20
#: Processing steps whose failure marks a document as failed (same idea as the work list).
_DELIVERY_PREFIX = "upload_to_"


def _iso(value: datetime | None) -> str | None:
    """Return *value* as ISO text, treating a naive timestamp as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _local_account(db: Session, user_id: str) -> LocalUser | None:
    """Return the local (email and password) account behind *user_id*, if there is one."""
    return (
        db.query(LocalUser)
        .filter(or_(LocalUser.email == user_id, LocalUser.username == user_id))
        .order_by(LocalUser.id)
        .first()
    )


def _documents(db: Session, user_id: str, since: datetime) -> dict[str, int]:
    """Count the account's documents by state; no document is read beyond its flags."""
    own = FileRecord.owner_id == user_id
    total, private, duplicates, superseded, recent, ai_recent, size = (
        db.query(
            func.count(FileRecord.id),
            func.sum(case((FileRecord.is_private.is_(True), 1), else_=0)),
            func.sum(case((FileRecord.is_duplicate.is_(True), 1), else_=0)),
            func.sum(case((FileRecord.superseded_by_id.isnot(None), 1), else_=0)),
            func.sum(case((FileRecord.created_at >= since, 1), else_=0)),
            func.sum(case(((FileRecord.created_at >= since) & FileRecord.ai_metadata.isnot(None), 1), else_=0)),
            func.coalesce(func.sum(FileRecord.file_size), 0),
        )
        .filter(own)
        .one()
    )

    failure = FileProcessingStep.status == "failure"
    delivery = FileProcessingStep.step_name.startswith(_DELIVERY_PREFIX, autoescape=True)
    per_file = (
        db.query(
            FileProcessingStep.file_id,
            func.max(case((failure & ~delivery, 1), else_=0)).label("processing_failed"),
            func.max(case((failure & delivery, 1), else_=0)).label("delivery_failed"),
        )
        .join(FileRecord, FileRecord.id == FileProcessingStep.file_id)
        .filter(own, failure, FileRecord.superseded_by_id.is_(None))
        .group_by(FileProcessingStep.file_id)
        .subquery()
    )
    failed, undelivered = db.query(
        func.coalesce(func.sum(per_file.c.processing_failed), 0),
        func.count(case(((per_file.c.delivery_failed == 1) & (per_file.c.processing_failed == 0), 1))),
    ).one()
    return {
        "total": int(total or 0),
        "private": int(private or 0),
        "duplicates": int(duplicates or 0),
        "superseded": int(superseded or 0),
        "failed": int(failed or 0),
        "delivery_incomplete": int(undelivered or 0),
        "received_in_period": int(recent or 0),
        "ai_processed_in_period": int(ai_recent or 0),
        "storage_bytes": int(size or 0),
    }


def _integrations(db: Session, user_id: str) -> list[dict[str, Any]]:
    """Return sources and destinations with their health, without config or credentials."""
    rows: list[dict[str, Any]] = []
    for item in (
        db.query(UserIntegration).filter(UserIntegration.owner_id == user_id).order_by(UserIntegration.id).all()
    ):
        if not item.is_active:
            health = "off"
        elif item.paused_at is not None:
            health = "paused"
        elif item.last_error:
            health = "error"
        else:
            health = "ok"
        rows.append(
            {
                "id": item.id,
                "kind": "integration",
                "direction": str(getattr(item.direction, "value", item.direction) or "").lower(),
                "type": str(getattr(item.integration_type, "value", item.integration_type) or ""),
                "name": item.name,
                "health": health,
                "last_used_at": _iso(item.last_used_at),
            }
        )
    for box in db.query(UserImapAccount).filter(UserImapAccount.owner_id == user_id).order_by(UserImapAccount.id):
        health = "off" if not box.is_active else ("error" if box.last_error else "ok")
        rows.append(
            {
                "id": box.id,
                "kind": "imap",
                "direction": "source",
                "type": "IMAP",
                "name": box.name,
                "health": health,
                "last_used_at": _iso(box.last_checked_at),
            }
        )
    return rows


def _sessions(db: Session, user_id: str, now: datetime) -> list[dict[str, Any]]:
    """Return the account's active sessions, newest activity first, without their tokens."""
    rows = (
        db.query(UserSession)
        .filter(UserSession.user_id == user_id, UserSession.is_revoked.is_(False))
        .order_by(UserSession.last_active_at.desc())
        .all()
    )
    result = []
    for row in rows:
        expires = row.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires is not None and expires <= now:
            continue
        result.append(
            {
                "id": row.id,
                "device": row.device_info or "",
                "ip_address": row.ip_address or "",
                "created_at": _iso(row.created_at),
                "last_active_at": _iso(row.last_active_at),
                "expires_at": _iso(row.expires_at),
            }
        )
    return result


def _tokens(db: Session, user_id: str) -> list[dict[str, Any]]:
    """Return the account's API tokens (prefix only, never the hash)."""
    rows = db.query(ApiToken).filter(ApiToken.owner_id == user_id).order_by(ApiToken.created_at.desc()).all()
    return [
        {
            "id": row.id,
            "name": row.name,
            "prefix": row.token_prefix,
            "is_active": bool(row.is_active),
            "created_at": _iso(row.created_at),
            "last_used_at": _iso(row.last_used_at),
            "expires_at": _iso(row.expires_at),
            "revoked_at": _iso(row.revoked_at),
        }
        for row in rows
    ]


def _audit(db: Session, user_id: str) -> list[dict[str, Any]]:
    """Return the latest audit entries of the account, without their free-text details."""
    rows = db.query(AuditLog).filter(AuditLog.user == user_id).order_by(AuditLog.timestamp.desc()).limit(AUDIT_LIMIT)
    return [
        {
            "timestamp": _iso(row.timestamp),
            "action": row.action,
            "resource_type": row.resource_type,
            "severity": row.severity,
        }
        for row in rows
    ]


def account_detail(db: Session, user_id: str, now: datetime | None = None) -> dict[str, Any] | None:
    """Return everything the admin page shows for *user_id*, or None when nothing is known about the account."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=USAGE_PERIOD_DAYS)
    profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
    local = _local_account(db, user_id)
    documents = _documents(db, user_id, since)
    last_sign_in = db.query(func.max(UserSession.created_at)).filter(UserSession.user_id == user_id).scalar()
    has_sessions = last_sign_in is not None
    if profile is None and local is None and documents["total"] == 0 and not has_sessions:
        return None

    last_upload = db.query(func.max(FileRecord.created_at)).filter(FileRecord.owner_id == user_id).scalar()
    tribes = db.query(TribeMembership).filter(TribeMembership.user_id == user_id).count()

    return {
        "user_id": user_id,
        "display_name": (profile.display_name if profile else None) or (local.display_name if local else None),
        "sign_in_method": "local" if local is not None else "oauth",
        "local_user_id": local.id if local is not None else None,
        "second_factor": second_factor.is_on(db, int(local.id)) if local is not None else None,
        "passkeys": len(passkeys.of_user(db, int(local.id))) if local is not None else None,
        "local_active": bool(local.is_active) if local is not None else None,
        "is_admin": bool(local.is_admin) if local is not None else None,
        "last_sign_in": _iso(last_sign_in),
        "last_upload": _iso(last_upload),
        "created_at": _iso((local.created_at if local else None) or (profile.created_at if profile else None)),
        "tribe_count": tribes,
        "plan": {
            "tier": (profile.subscription_tier if profile else None) or "free",
            "billing_cycle": (profile.subscription_billing_cycle if profile else None) or "monthly",
            "is_complimentary": bool(profile.is_complimentary) if profile else False,
            "is_blocked": bool(profile.is_blocked) if profile else False,
            "daily_upload_limit": profile.daily_upload_limit if profile else None,
        },
        "ai": {
            # None means the instance default applies.
            "processing_enabled": profile.ai_processing_enabled if profile else None,
            "own_ai_key": bool(profile and profile.ai_byok_provider),
            "own_ocr_key": bool(profile and profile.ocr_byok_provider),
        },
        "usage_period_days": USAGE_PERIOD_DAYS,
        "documents": documents,
        "integrations": _integrations(db, user_id),
        "sessions": _sessions(db, user_id, now),
        "tokens": _tokens(db, user_id),
        "audit": _audit(db, user_id),
    }
