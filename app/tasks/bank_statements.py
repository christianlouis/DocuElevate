"""Read the lines of a filed statement PDF by rule (#1632), and one of them with AI after a click (#1804)."""

import logging
from types import SimpleNamespace
from typing import Any

from app.celery_app import celery
from app.database import SessionLocal
from app.models import BankLine, FileRecord, FinancialAccountDocument
from app.services.bank_lines import QUEUED, READING, has_lines, read_statement, store_statement
from app.services.missing_documents import arrived
from app.tasks.payment_matching import match_payments
from app.utils.ai_consent import ai_enabled_for_file
from app.utils.bank_statement_ai import MAX_TEXT_CHARS, read_with_ai
from app.utils.bank_statement_pdf import pdf_text
from app.utils.financial_accounts import link_statement
from app.utils.protection import LEVEL_E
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


def link_statement_or_payment(file_id: int | None) -> None:
    """Tick a statement (#1630) and read its lines (#1632), or find the payment of a receipt (#1606).

    Called once the document's metadata is in the database, because both look at its type, date and sender.
    Never stops the pipeline.
    """
    if file_id is None:
        return
    try:
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            if record is not None:
                arrived(db, record)
            link = link_statement(db, record) if record is not None else None
            db.commit()
            has_lines = (
                link is None
                and record is not None
                and record.owner_id is not None
                and db.query(BankLine.id).filter(BankLine.owner_id == record.owner_id).first() is not None
            )
            owner = str(record.owner_id) if has_lines and record is not None else None
        if link is not None:
            read_bank_statement.delay(file_id)
        elif owner is not None:
            match_payments.delay(owner, file_id)
    except Exception as exc:  # noqa: BLE001 - the document itself must go on
        logger.warning("Could not link file %s to an account (%s)", file_id, type(exc).__name__)


#: A text layer shorter than this is a scan's page number or stamp; the recognised text says more.
MIN_TEXT_CHARS = 200


def _link_of(db: Any, file_id: int) -> Any:
    return db.query(FinancialAccountDocument).filter(FinancialAccountDocument.file_id == file_id).first()


def _prepare(db: Any, file_id: int) -> tuple[dict[str, object] | None, Any, str]:
    """Return a result that ends the task, or the document's ids and its text for the AI."""
    record, link = db.get(FileRecord, file_id), _link_of(db, file_id)
    if record is None or link is None or link.ai_state != QUEUED:
        return {"status": "not_asked", "new": 0}, None, ""  # only a click queues it, and one click pays once
    if has_lines(db, record):
        return {"status": "read", "new": 0}, None, ""
    path = source_of(record)
    is_pdf = path is not None and path.suffix.lower() == ".pdf"
    if is_pdf:
        result = read_statement(db, record, str(path))
        if result["status"] in ("read", "not_linked"):
            return result, None, ""
    if record.protection_level == LEVEL_E or not ai_enabled_for_file(file_id, db=db):
        return {"status": "off", "new": 0}, None, ""
    text = pdf_text(str(path)).strip("\f\n ") if is_pdf else ""
    if len(text) < MIN_TEXT_CHARS:
        text = str(record.ocr_text or "") or text
    if not text.strip():
        return {"status": "no_lines", "new": 0}, None, ""
    if len(text) > MAX_TEXT_CHARS:
        return {"status": "too_long", "new": 0}, None, ""
    return None, SimpleNamespace(id=record.id, owner_id=record.owner_id, tribe_id=record.tribe_id), text


@celery.task(name="app.tasks.bank_statements.read_bank_statement_with_ai", soft_time_limit=600, time_limit=660)
def read_bank_statement_with_ai(file_id: int) -> dict[str, object]:
    """Read one statement with AI because its owner clicked; at most one AI call.

    The rules go first, they cost nothing. The AI's lines pass the same balance check; what fails stores nothing.
    """
    owner = ""
    try:
        with SessionLocal() as db:
            result, document, text = _prepare(db, file_id)
            if result is not None and result["status"] == "not_asked":
                return result
            link = _link_of(db, file_id)
            owner = str(link.owner_id)
            link.ai_state = READING if result is None else _state(result)
            db.commit()
        if result is None:
            statement = read_with_ai(document, text)  # without a database connection: this can take minutes
            with SessionLocal() as db:
                record, link = db.get(FileRecord, file_id), _link_of(db, file_id)
                if record is None or link is None:
                    return {"status": "gone", "new": 0}
                result = store_statement(db, record, statement)
                link.ai_state = _state(result)
                db.commit()
    except Exception as exc:  # noqa: BLE001 - the page has to say that it did not work
        logger.warning("Reading statement %s with AI failed: %s", file_id, type(exc).__name__)
        with SessionLocal() as db:
            link = _link_of(db, file_id)
            if link is not None:
                link.ai_state = "failed"
                db.commit()
        return {"status": "failed", "new": 0}
    if result["new"]:
        match_payments.delay(owner)
    logger.info("Statement %s with AI: %s, %s new line(s)", file_id, result["status"], result["new"])
    return result


def _state(result: dict[str, object]) -> str | None:
    """What the page shows afterwards; nothing once the lines are there."""
    return None if result["status"] in ("read", "not_linked") else str(result["status"])
