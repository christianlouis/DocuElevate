"""Send app codes to invited members (#1595)."""

from __future__ import annotations

from app.celery_app import celery
from app.database import SessionLocal
from app.services.app_welcome import send_due_mails


@celery.task(name="app.tasks.app_welcome.send_due_app_codes", soft_time_limit=240, time_limit=300)
def send_due_app_codes() -> dict[str, int]:
    """Mail the code after the first click on the app link, and one reminder after three days."""
    with SessionLocal() as db:
        return send_due_mails(db)
