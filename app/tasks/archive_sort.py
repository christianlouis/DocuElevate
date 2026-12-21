"""Copy a sorted archive plan into Dropbox (#1610).  Resumable: only pending items are copied."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.models import ArchiveSortRun, UserIntegration
from app.utils.archive_sort import copy_pending

logger = logging.getLogger(__name__)

BATCH = 200


@celery.task(name="app.tasks.archive_sort.run_archive_sort", soft_time_limit=540, time_limit=600)
def run_archive_sort(run_id: int) -> str:
    """Copy one batch of the run, then queue the next batch until nothing is pending.

    Idempotent: items that are already copied, already there or failed are not touched again.
    """
    from app.tasks.dropbox_corpus_import import _dropbox_client

    with SessionLocal() as db:
        run = db.query(ArchiveSortRun).filter(ArchiveSortRun.id == run_id).first()
        if run is None or run.state in ("done", "failed"):
            return "skipped"
        integration = (
            db.query(UserIntegration)
            .filter(UserIntegration.id == run.integration_id, UserIntegration.owner_id == run.owner_id)
            .first()
        )
        if integration is None:
            run.state = "failed"
            db.commit()
            return "failed"
        try:
            client = _dropbox_client(integration)
        except RuntimeError:
            run.state = "failed"
            db.commit()
            logger.warning("Archive sort run %s: Dropbox credentials incomplete", run_id)
            return "failed"
        run.state = "running"
        db.commit()
        remaining = copy_pending(db, run, client, batch=BATCH)
        if remaining:
            run_archive_sort.delay(run_id)
            return "running"
        run.state = "done"
        db.commit()
        logger.info("Archive sort run %s done", run_id)
        return "done"
