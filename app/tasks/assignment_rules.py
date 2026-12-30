"""Go through a person's letters again after they wrote, changed or removed a rule."""

import logging

from app.celery_app import celery
from app.database import SessionLocal
from app.models import AssignmentRule
from app.utils.assignment_rules import address_existing, note_all
from app.utils.tax_places import sort_again

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.assignment_rules.apply_rules", soft_time_limit=1740, time_limit=1800)
def apply_rules(owner_id: str, give_rule_id: int | None = None) -> int:
    """Bring the archive of *owner_id* in step with their rules. Safe to run twice.

    *give_rule_id* is a rule whose letters that are already there shall go to the member it names.
    """
    with SessionLocal() as db:
        changed = note_all(db, owner_id)
        sort_again(db, owner_id)  # also after an answer about one letter, which is noted already
        given = 0
        rule = db.get(AssignmentRule, give_rule_id) if give_rule_id else None
        if rule is not None and rule.owner_id == owner_id:
            given = address_existing(db, rule)
    logger.info("Applied the rules of a person: %s letters changed, %s given to a member", changed, given)
    return changed + given


def queue_rules(owner_id: str, give_rule_id: int | None = None) -> bool:
    """Queue :func:`apply_rules`; never raises, because the rule is stored already."""
    try:
        apply_rules.delay(owner_id, give_rule_id)
        return True
    except Exception as exc:  # noqa: BLE001 - the next change goes through all letters again
        logger.warning("Could not queue the rules of a person (%s)", type(exc).__name__)
        return False
