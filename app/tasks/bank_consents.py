"""Fetch the lines of accounts read through Enable Banking (#1633). Task arguments hold ids only, never a key."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.models import BankConnection
from app.services import enable_banking as service
from app.services.fints_client import BankError

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.bank_consents.fetch_bank_consent", soft_time_limit=540, time_limit=600)
def fetch_bank_consent(connection_id: int) -> dict[str, int | str]:
    """Fetch new lines for one consent.  Idempotent; an error is kept with the connection and shown on the page."""
    if not service.enabled():
        return {"status": "off"}
    with SessionLocal() as db:
        conn = db.get(BankConnection, connection_id)
        if conn is None or conn.provider != service.PROVIDER or conn.status != "active":
            return {"status": "skipped"}
        try:
            counts = service.fetch(db, conn)
        except BankError as error:
            return {"status": error.code}
    logger.info("Bank consent %s: %s new lines from %s accounts", connection_id, counts["new"], counts["accounts"])
    return {"status": "done", **counts}


@celery.task(name="app.tasks.bank_consents.fetch_all_bank_consents", soft_time_limit=60, time_limit=90)
def fetch_all_bank_consents() -> int:
    """Once a day: queue every valid consent.  Banks allow about four fetches a day without the person."""
    if not service.enabled():
        return 0
    with SessionLocal() as db:
        ids = [
            row[0]
            for row in db.query(BankConnection.id).filter(
                BankConnection.provider == service.PROVIDER, BankConnection.status == "active"
            )
        ]
    for connection_id in ids:
        fetch_bank_consent.delay(connection_id)
    return len(ids)
