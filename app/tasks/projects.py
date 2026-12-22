"""Look through the archive for projects (#1564): documents of one project, and new projects to suggest."""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord, Project
from app.utils.project_delivery import queue_for_files
from app.utils.project_similar import suggest_for
from app.utils.projects import match_project, projects_of, suggest_projects

logger = logging.getLogger(__name__)


@celery.task(name="app.tasks.projects.match_project_documents", soft_time_limit=840, time_limit=900)
def match_project_documents(project_id: int) -> dict[str, int]:
    """Suggest the documents of the archive that carry a mark of the project. Safe to repeat."""
    with SessionLocal() as db:
        project = db.get(Project, project_id)
        if project is None or project.status != "active":
            return {"suggested": 0, "confirmed": 0}
        assigned: list[int] = []
        counts = match_project(db, project, assigned)
        db.commit()
        queue_for_files(db, str(project.owner_id), assigned)
    logger.info("Project %s: %s", project_id, counts)
    return counts


@celery.task(name="app.tasks.projects.suggest_similar_project", soft_time_limit=120, time_limit=150)
def suggest_similar_project(file_id: int) -> str:
    """Suggest a project by similarity, or by AI when that is switched on. Safe to repeat."""
    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        if record is None:
            return "none"
        row = suggest_for(db, record, use_ai=settings.project_ai_enabled)
        source = str(row.source) if row is not None else "none"
        try:
            db.commit()
        except IntegrityError:
            db.rollback()  # a mark led there meanwhile
            return "none"
    return source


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


def queue_similar(db: Session, record: FileRecord) -> bool:
    """Queue the comparison for a new document whose owner has projects; never raises."""
    try:
        if not record.owner_id or not projects_of(db, str(record.owner_id)):
            return False
    except Exception:  # noqa: BLE001 - projects are optional
        return False
    return _queue(suggest_similar_project, record.id)


def _queue(task: object, argument: object) -> bool:
    try:
        task.delay(argument)  # type: ignore[attr-defined]
        return True
    except Exception as exc:  # noqa: BLE001 - what the person saved stays saved when the queue is unreachable
        logger.warning("Could not queue the project search (%s)", type(exc).__name__)
        return False
