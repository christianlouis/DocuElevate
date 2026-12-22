"""Read the lines of a filed statement PDF by rule (#1632)."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.models import FileRecord
from app.services.bank_lines import read_statement
from app.tasks.payment_matching import match_payments
from app.utils.tax_folder import source_of

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.bank_statements.read_bank_statement", soft_time_limit=150, time_limit=180)
def read_bank_statement(file_id: int) -> dict[str, object]:
    """Store the lines of one statement. Idempotent: lines that are there already are not added again."""
    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        path = source_of(record) if record is not None else None
        if record is None or path is None or path.suffix.lower() != ".pdf":
            return {"status": "no_pdf", "new": 0}
        result = read_statement(db, record, str(path))
        owner = str(record.owner_id)
        db.commit()
    if result["new"]:
        match_payments.delay(owner)
    # Counts only: amounts and names never go into the log.
    logger.info("Statement %s: %s, %s new line(s)", file_id, result["status"], result["new"])
    return result
