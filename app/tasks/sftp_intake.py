"""Turn finished SFTP uploads into documents of the uploader (#1707)."""

from __future__ import annotations

import fcntl
import logging
import os
import shutil

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.tasks.watch_folder_tasks import _enqueue_file, _is_allowed_file
from app.utils import sftp_spool
from app.utils.filename_utils import sanitize_filename
from app.utils.workdir_capacity import intake_allowed

logger = logging.getLogger(__name__)

# A finished upload rests this long so a client can still rename it (upload as "x.tmp", then rename to "x.pdf").
SETTLE_SECONDS = 5.0
BATCH = 200


def _quota_allows(owner_id: str) -> bool:
    if not settings.multi_user_enabled:
        return True
    from app.utils.subscription import QuotaExceeded, check_upload_allowed, get_user_tier_id

    with SessionLocal() as db:
        try:
            check_upload_allowed(db, owner_id, get_user_tier_id(db, owner_id))
        except QuotaExceeded:
            return False
    return True


@celery.task(name="app.tasks.sftp_intake.ingest_sftp_uploads", soft_time_limit=240, time_limit=300)
def ingest_sftp_uploads() -> dict[str, int]:
    """Hand finished uploads to the processing pipeline. Safe to run more than once at the same time."""
    result = {"ingested": 0, "rejected": 0, "waiting": 0}
    if not settings.sftp_intake_enabled:
        return result
    sftp_spool.ensure_dirs()
    lock_path = os.path.join(sftp_spool.spool_dir(), ".ingest.lock")
    with open(lock_path, "a") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return result
        over_quota: set[str] = set()
        for upload in sftp_spool.ready_uploads(min_age_seconds=SETTLE_SECONDS)[:BATCH]:
            filename = sanitize_filename(upload.filename) or "scan.pdf"
            if not _is_allowed_file(filename):
                logger.info("SFTP upload rejected: file type is not accepted")
                sftp_spool.discard(upload.upload_id)
                result["rejected"] += 1
                continue
            if not intake_allowed():
                result["waiting"] += 1
                break
            if upload.owner_id in over_quota or not _quota_allows(upload.owner_id):
                # Kept in the spool, like mail during a paused plan, and taken in once the plan allows it.
                over_quota.add(upload.owner_id)
                result["waiting"] += 1
                continue
            dest = os.path.join(settings.workdir, f"sftp_{upload.upload_id}_{filename}")
            try:
                shutil.copyfile(upload.data_path, dest)
            except OSError as exc:
                logger.error("Could not copy an SFTP upload into the work directory: %s", exc)
                result["waiting"] += 1
                continue
            _enqueue_file(dest, filename=filename, owner_id=upload.owner_id)
            sftp_spool.discard(upload.upload_id)
            result["ingested"] += 1
    if result["ingested"] or result["rejected"]:
        logger.info("SFTP intake: %s", result)
    return result
