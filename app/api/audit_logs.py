"""
Audit log REST API endpoints.

Provides read-only access to the comprehensive audit log for admin users.
Events are append-only — there are no update or delete endpoints.
"""

import csv
import io
import json
import logging
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.utils.audit_service import count_events, query_events, record_change
from app.utils.tax_folder import csv_cell

logger = logging.getLogger(__name__)

router = APIRouter()

DbSession = Annotated[Session, Depends(get_db)]


def _require_admin(request: Request) -> dict:
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user


MAX_EXPORT_ROWS = 100_000
_EXPORT_COLUMNS = (
    "id",
    "timestamp",
    "user",
    "action",
    "resource_type",
    "resource_id",
    "ip_address",
    "severity",
    "details",
)

AdminUser = Annotated[dict, Depends(_require_admin)]


@router.get("/audit-logs")
async def list_audit_logs(
    request: Request,
    db: DbSession,
    _admin: AdminUser,
    action: Annotated[str | None, Query(description="Filter by action (exact match)")] = None,
    user: Annotated[str | None, Query(description="Filter by username")] = None,
    resource_type: Annotated[str | None, Query(description="Filter by resource type")] = None,
    severity: Annotated[str | None, Query(description="Filter by severity level")] = None,
    since: Annotated[datetime | None, Query(description="Only events at or after this ISO-8601 timestamp")] = None,
    until: Annotated[datetime | None, Query(description="Only events at or before this ISO-8601 timestamp")] = None,
    limit: Annotated[int, Query(ge=1, le=500, description="Max rows to return")] = 50,
    offset: Annotated[int, Query(ge=0, description="Rows to skip for pagination")] = 0,
) -> dict[str, Any]:
    """Return audit log entries with optional filtering and pagination.

    Requires authentication. Returns events in reverse chronological order.
    """
    entries = query_events(
        db,
        action=action,
        user=user,
        resource_type=resource_type,
        severity=severity,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
    total = count_events(
        db,
        action=action,
        user=user,
        resource_type=resource_type,
        severity=severity,
        since=since,
        until=until,
    )
    return {
        "items": [_serialize(e) for e in entries],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/audit-logs/export")
def export_audit_logs(
    request: Request,
    db: DbSession,
    _admin: AdminUser,
    file_format: Annotated[Literal["csv", "json"], Query(alias="format", description="File format")] = "csv",
    action: Annotated[str | None, Query(description="Filter by action (exact match)")] = None,
    user: Annotated[str | None, Query(description="Filter by username")] = None,
    resource_type: Annotated[str | None, Query(description="Filter by resource type")] = None,
    severity: Annotated[str | None, Query(description="Filter by severity level")] = None,
    since: Annotated[datetime | None, Query(description="Only events at or after this ISO-8601 timestamp")] = None,
    until: Annotated[datetime | None, Query(description="Only events at or before this ISO-8601 timestamp")] = None,
) -> Response:
    """Download all entries that match the filters, newest first.

    Never cuts the list short: more than ``MAX_EXPORT_ROWS`` matches answer 413, so that the caller picks a
    shorter period. The export itself is written to the audit log.
    """
    filters: dict[str, Any] = {
        "action": action,
        "user": user,
        "resource_type": resource_type,
        "severity": severity,
        "since": since,
        "until": until,
    }
    total = count_events(db, **filters)
    if total > MAX_EXPORT_ROWS:
        raise HTTPException(
            status_code=413,
            detail=f"{total} entries match, at most {MAX_EXPORT_ROWS} fit in one export. Choose a shorter period.",
        )
    rows = [_serialize(entry) for entry in query_events(db, **filters, limit=MAX_EXPORT_ROWS)]
    if file_format == "json":
        content = json.dumps(rows, ensure_ascii=False, indent=2)
        media_type = "application/json"
    else:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(_EXPORT_COLUMNS)
        for row in rows:
            details = json.dumps(row["details"], ensure_ascii=False) if row["details"] is not None else None
            writer.writerow([csv_cell({**row, "details": details}[column]) for column in _EXPORT_COLUMNS])
        content = "\ufeff" + buffer.getvalue()
        media_type = "text/csv; charset=utf-8"
    record_change(
        db,
        request,
        action="audit_log.export",
        resource_type="audit_log",
        details={"format": file_format, "entries": len(rows)},
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="audit-log.{file_format}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/audit-logs/actions")
async def list_distinct_actions(
    request: Request,
    db: DbSession,
    _admin: AdminUser,
) -> list[str]:
    """Return the distinct action values present in the audit log."""
    from app.models import AuditLog

    rows = db.query(AuditLog.action).distinct().order_by(AuditLog.action).all()
    return [r[0] for r in rows]


@router.get("/audit-logs/users")
async def list_distinct_users(
    request: Request,
    db: DbSession,
    _admin: AdminUser,
) -> list[str]:
    """Return the distinct user values present in the audit log."""
    from app.models import AuditLog

    rows = db.query(AuditLog.user).distinct().order_by(AuditLog.user).all()
    return [r[0] for r in rows]


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def _serialize(entry) -> dict[str, Any]:
    """Convert an AuditLog row to a JSON-safe dict."""
    return {
        "id": entry.id,
        "timestamp": entry.timestamp.isoformat() if entry.timestamp else None,
        "user": entry.user,
        "action": entry.action,
        "resource_type": entry.resource_type,
        "resource_id": entry.resource_id,
        "ip_address": entry.ip_address,
        "details": json.loads(entry.details) if entry.details else None,
        "severity": entry.severity,
    }
