"""Turn incoming mails into documents (#1557)."""

from __future__ import annotations

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.services import inbound_mail, mail_copies

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.inbound_mail.process_inbound_mail", soft_time_limit=240, time_limit=300)
def process_inbound_mail(mail_id: int) -> str:
    """Hand the attachments of one mail to the document pipeline. Safe to run more than once."""
    with SessionLocal() as db:
        return inbound_mail.process(db, mail_id)


@celery.task(name="app.tasks.inbound_mail.sweep_inbound_mails", soft_time_limit=240, time_limit=300)
def sweep_inbound_mails() -> dict[str, int]:
    """Start mails that got stuck and remove originals that never became a document."""
    with SessionLocal() as db:
        result = inbound_mail.sweep(db)
    for mail_id in result.pop("ids"):
        inbound_mail.enqueue(mail_id)
    return result


@celery.task(name="app.tasks.inbound_mail.sync_mail_copies", soft_time_limit=100, time_limit=120)
def sync_mail_copies() -> dict[str, int]:
    """Bring routes and destinations of mail copies at Cloudflare up to date (#1634). Safe to run more than once."""
    if not mail_copies.available():
        return {}
    with SessionLocal() as db:
        try:
            return mail_copies.sync(db)
        except mail_copies.CloudflareError as exc:
            logger.warning("Mail copies not synchronised, trying again with the next run: %s", exc)
            return {}
