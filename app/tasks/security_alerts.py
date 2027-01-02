"""Warn about unusual sign-ins and changed security settings."""

import logging

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.services import security_alerts
from app.utils import ip_origin

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.security_alerts.send_security_alerts", soft_time_limit=120, time_limit=150)
def send_security_alerts() -> dict[str, int]:
    """Look at the new security events. Safe to repeat: every event is judged once."""
    with SessionLocal() as db:
        result = security_alerts.run(db)
    if result["messages"]:
        logger.info("Security warnings sent: %d", result["messages"])
    return result


@celery.task(name="app.tasks.security_alerts.tend_security_events", soft_time_limit=540, time_limit=600)
def tend_security_events() -> dict[str, int | bool]:
    """Delete old events and renew the list of networks while the warnings are switched on."""
    with SessionLocal() as db:
        deleted = security_alerts.clean_up(db)
    renewed = False
    if settings.security_alerts_enabled:
        try:
            renewed = ip_origin.refresh()
        except Exception as exc:
            logger.warning("The list of networks could not be renewed: %s", type(exc).__name__)
    return {"deleted": deleted, "renewed": renewed}
