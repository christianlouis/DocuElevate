"""Look through the archive for projects (#1564): documents of one project, and new projects to suggest."""

import logging
from datetime import datetime, timedelta, timezone

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord, Project
from app.utils.projects import match_project, suggest_projects

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.projects.match_project_documents", soft_time_limit=840, time_limit=900)
def match_project_documents(project_id: int) -> dict[str, int]:
    """Suggest the documents of the archive that carry a mark of the project. Safe to repeat."""
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None or project.status != "active":
            return {"suggested": 0, "confirmed": 0}
        counts = match_project(db, project)
        db.commit()
    logger.info("Project %s: %s", project_id, counts)
    return counts


@celery.task(name="app.tasks.projects.suggest_projects_for_owner", soft_time_limit=840, time_limit=900)
def suggest_projects_for_owner(owner_id: str) -> int:
    """Suggest new projects for one person. Safe to repeat: known and refused addresses are skipped."""
    with SessionLocal() as db:
        created = suggest_projects(db, owner_id)
        db.commit()
    logger.info("Project suggestions created: %s", created)
    return created


@celery.task(name="app.tasks.projects.suggest_projects_for_all", soft_time_limit=120, time_limit=150)
def suggest_projects_for_all() -> int:
    """Queue the search for everybody who got documents within the last week."""
    if not settings.project_suggestions_enabled:
        return 0
    since = datetime.now(timezone.utc) - timedelta(days=8)
    with SessionLocal() as db:
        owners = [
            owner
            for (owner,) in db.query(FileRecord.owner_id)
            .filter(FileRecord.owner_id.isnot(None), FileRecord.created_at >= since)
            .distinct()
        ]
    for owner in owners:
        suggest_projects_for_owner.delay(owner)
    return len(owners)


def queue_match(project_id: int) -> bool:
    """Queue the search for one project; never raises."""
    return _queue(match_project_documents, project_id)


def queue_suggestions(owner_id: str) -> bool:
    """Queue the search for new projects of one person; never raises."""
    return _queue(suggest_projects_for_owner, owner_id)


def _queue(task: object, argument: object) -> bool:
    try:
        task.delay(argument)  # type: ignore[attr-defined]
        return True
    except Exception as exc:  # noqa: BLE001 - what the person saved stays saved when the queue is unreachable
        logger.warning("Could not queue the project search (%s)", type(exc).__name__)
        return False
