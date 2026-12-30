"""Apply a reviewed merge of single-page scans (#1394).

The task writes one PDF with the pages of the source files in order and hands it to the normal intake, which
creates a new document with its own metadata and delivery. The source files stay stored and downloadable.
Running it twice for one proposal does nothing the second time.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

from app.celery_app import celery
from app.database import SessionLocal
from app.models import DocumentMergeProposal, FileRecord
from app.services.document_merge import (
    merge_dir,
    merged_filename,
    proposal_file_ids,
    write_merged_pdf,
)
from app.utils.received_pages import text_on_some_pages

logger = logging.getLogger(__name__)


@celery.task(name="apply_document_merge", bind=True, soft_time_limit=300, time_limit=360, acks_late=True)
def apply_document_merge(self, proposal_id: int) -> dict:
    """Merge the files of proposal *proposal_id* into one new document."""
    from app.tasks.process_document import process_document

    with SessionLocal() as db:
        row = db.get(DocumentMergeProposal, proposal_id)
        if row is None:
            return {"status": "missing"}
        if row.status == "applied":
            return {"status": "applied", "proposal_id": proposal_id}
        if row.status != "applying":
            # The API sets "applying" before it queues this task; anything else was decided meanwhile.
            return {"status": row.status, "proposal_id": proposal_id}

        ids = proposal_file_ids(row)
        records = {r.id: r for r in db.query(FileRecord).filter(FileRecord.id.in_(ids)).all()}
        if len(records) != len(ids) or any(records[i].owner_id != row.owner_id for i in ids):
            row.status = "proposed"
            db.commit()
            logger.warning("Merge proposal %s: source files changed, not applied", proposal_id)
            return {"status": "sources_changed", "proposal_id": proposal_id}

        ordered = [records[i] for i in ids]
        name = merged_filename(ordered, proposal_id)
        out_path = os.path.join(merge_dir(), name)
        try:
            filehash, sources = write_merged_pdf(db, ordered, out_path)
        except (OSError, ValueError) as exc:
            row.status = "proposed"
            db.commit()
            logger.warning("Merge proposal %s could not be written: %s", proposal_id, type(exc).__name__)
            return {"status": "failed", "proposal_id": proposal_id}

        first = ordered[0]
        row.merged_path = out_path
        row.merged_filehash = filehash
        row.merged_sources = json.dumps(sources)
        row.status = "applied"
        row.resolved_at = datetime.now(timezone.utc)
        db.commit()
        owner_id, source_integration_id = first.owner_id, first.source_integration_id

    recognize = {"force_cloud_ocr": True} if text_on_some_pages(out_path) else {}
    process_document.delay(
        out_path,
        name,
        owner_id=owner_id,
        source_integration_id=source_integration_id,
        split_checked=True,
        **recognize,
    )
    logger.info("Merge proposal %s applied: %d files into one document", proposal_id, len(ids))
    return {"status": "applied", "proposal_id": proposal_id}
