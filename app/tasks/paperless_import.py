"""Run a Paperless-ngx archive import in slices, so it survives restarts (#1708)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.models import PaperlessImportJob
from app.services.paperless_import import run_job

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.paperless_import.run_paperless_import", soft_time_limit=840, time_limit=900)
def run_paperless_import(job_id: str) -> str:
    """Import a few pages, then queue the next slice. Safe to run again for the same job."""
    with SessionLocal() as db:
        job = db.query(PaperlessImportJob).filter_by(id=job_id).first()
        if job is None or job.state in ("done", "failed", "cancelled"):
            return "nothing to do"
        finished = run_job(db, job)
        state = job.state
    if not finished:
        run_paperless_import.delay(job_id)
    return state
