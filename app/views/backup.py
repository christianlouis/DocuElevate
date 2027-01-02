"""
Backup management dashboard view – admin only.
"""

import logging

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BackupRecord
from app.services.security_events import BACKUP_LIST, note_admin_action
from app.views.base import APIRouter, get_db, require_login, templates
from app.views.settings import require_admin_access

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/admin/backup")
@require_login
@require_admin_access
async def backup_dashboard(request: Request, db: Session = Depends(get_db)):
    """Backup management dashboard – admin only."""
    note_admin_action(db, request, BACKUP_LIST)
    try:
        records = db.query(BackupRecord).order_by(*BackupRecord.newest_first()).limit(500).all()

        # Summarise counts per tier
        counts: dict[str, int] = {"hourly": 0, "daily": 0, "weekly": 0}
        for r in records:
            if r.backup_type in counts:
                counts[r.backup_type] += 1

        from app.tasks.backup_tasks import _archive_ext_for_backend, _db_backend, backup_storage_status

        storage = backup_storage_status()
        # Use the same filesystem snapshot as the backup safety checks.  DB
        # records can include stale paths or omit archives created outside the
        # current result window and must not be presented as disk usage.
        total_size = int(storage["backup_bytes"])
        last_failure = records[0] if records and records[0].status == "failed" else None
        last_verification = next((r for r in records if r.verification_status is not None), None)
        verification_enabled = getattr(settings, "backup_restore_verification_enabled", False) is True
        verification_healthy = not verification_enabled or (
            last_verification is not None and last_verification.verification_status == "passed"
        )

        from app.utils import stamp_renewal
        from app.utils.original_copy import copy_status

        return templates.TemplateResponse(
            "backup.html",
            {
                "request": request,
                "records": records,
                "counts": counts,
                "total_size": total_size,
                "backup_enabled": getattr(settings, "backup_enabled", True),
                "backup_restore_verification_enabled": verification_enabled,
                "backup_restore_verification_healthy": verification_healthy,
                "backup_remote_destination": getattr(settings, "backup_remote_destination", None),
                "original_copies": copy_status(db),
                "stamps": stamp_renewal.status(db),
                "stamp_renewal_enabled": settings.arrival_stamp_renewal_enabled,
                "backup_retain_hourly": getattr(settings, "backup_retain_hourly", 96),
                "backup_retain_daily": getattr(settings, "backup_retain_daily", 21),
                "backup_retain_weekly": getattr(settings, "backup_retain_weekly", 13),
                "backup_storage": storage,
                "backup_storage_free_mib": int(storage["free_bytes"]) // 1048576,
                "backup_storage_budget_mib": int(storage["max_local_bytes"]) // 1048576,
                "backup_storage_used_mib": int(storage["backup_bytes"]) // 1048576,
                "backup_storage_reserve_mib": int(storage["min_free_bytes"]) // 1048576,
                "last_backup_failure": last_failure,
                "last_backup_verification": last_verification,
                "backup_archive_extension": _archive_ext_for_backend(_db_backend()),
                "app_version": settings.version,
            },
        )
    except Exception as e:
        logger.error(f"Error loading backup dashboard: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to load backup dashboard",
        )
