"""Worker side of the facts backfill (#1528): one batch per task, at backlog priority behind new intake."""

from __future__ import annotations

import logging

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.utils.fact_backfill import run_batch

logger = logging.getLogger(__name__)

#: Seconds between two batches, so a run cannot flood the AI provider.
BATCH_SPACING_SECONDS = 2


def queue_fact_backfill(job_id: int, countdown: int | None = None) -> None:
    """Queue the next batch of a run at backlog priority, so new uploads on the same queue go first."""
    run_fact_backfill.apply_async(args=[job_id], priority=settings.corpus_backfill_task_priority, countdown=countdown)


@celery.task(name="run_fact_backfill", soft_time_limit=540, time_limit=600)
def run_fact_backfill(job_id: int) -> dict:
    """Handle one batch of a facts backfill run and queue the next while the run goes on."""
    with SessionLocal() as db:
        more = run_batch(db, job_id)
    if more:
        queue_fact_backfill(job_id, countdown=BATCH_SPACING_SECONDS)
    return {"job_id": job_id, "more": more}
