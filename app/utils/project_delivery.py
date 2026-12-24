"""Destinations that only take the documents of certain projects (#1564).

A destination with ``project_ids`` in its config is an extra copy for a project, usually a folder other people can
see. It never replaces the normal filing: it does not count as one of the owner's destinations and only receives
documents the owner has in one of these projects. Private documents and level E never go there, and it gets no
companion files, overviews or notes, because these speak about other documents too.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.models import FileRecord, IntegrationDirection, IntegrationType, Project, ProjectDocument, UserIntegration
from app.utils.protection import LEVEL_E
from app.utils.receipt_inbox import already_sent, delivery_path_of

logger = logging.getLogger(__name__)

PROJECTS_KEY = "project_ids"
MAX_PROJECT_IDS = 50
#: Most documents one request to send earlier documents queues.
SLICE = 100
#: Reason of a skipped delivery, read by :func:`app.utils.destination_rules.describe_skip`.
NOT_IN_PROJECT = "not_in_project"


class ProjectDestinationError(ValueError):
    """The list of projects cannot be stored."""


def is_project_destination(cfg: Any) -> bool:
    """Return whether the destination is limited to projects. An unusable list counts as limited."""
    return isinstance(cfg, dict) and cfg.get(PROJECTS_KEY) is not None


def tribe_webhooks() -> Any:
    """SQL condition: a webhook that belongs to a Tribe (#1558) and not to the person who set it up."""
    return and_(
        UserIntegration.integration_type == IntegrationType.OUTGOING_WEBHOOK,
        UserIntegration.config.contains('"scope": "tribe"'),
    )


def everyday_destinations() -> Any:
    """SQL condition: the destination takes part in the normal filing of its owner."""
    return or_(
        UserIntegration.config.is_(None),
        and_(~UserIntegration.config.contains(f'"{PROJECTS_KEY}"'), ~tribe_webhooks()),
    )


def _ids(cfg: dict[str, Any]) -> set[int]:
    raw = cfg.get(PROJECTS_KEY)
    return {i for i in raw if isinstance(i, int) and not isinstance(i, bool)} if isinstance(raw, list) else set()


def clean_project_ids(db: Session, owner_id: str, raw: Any) -> list[int] | None:
    """Return the ids to store, or None for a normal destination. Every project must be the owner's own."""
    if raw is None or raw == []:
        return None
    if not isinstance(raw, list) or len(raw) > MAX_PROJECT_IDS or any(type(i) is not int for i in raw):
        raise ProjectDestinationError("project_ids is a list of ids")
    ids = sorted(set(raw))
    own = db.query(Project.id).filter(
        Project.owner_id == owner_id, Project.id.in_(ids), Project.status.in_(("active", "archived"))
    )
    if {int(i) for (i,) in own} != set(ids):
        raise ProjectDestinationError("Unknown project")
    return ids


def blocked(db: Session, cfg: dict[str, Any], record: Any, owner_id: str | None) -> bool:
    """Return whether *record* must not go to this project destination. Normal destinations never block here."""
    if not is_project_destination(cfg):
        return False
    if record is None or not owner_id or record.owner_id != owner_id:
        return True
    if record.is_private or record.protection_level == LEVEL_E:
        return True
    ids = _ids(cfg)
    if not ids:
        return True
    found = (
        db.query(ProjectDocument.id)
        .join(Project, Project.id == ProjectDocument.project_id)
        .filter(
            ProjectDocument.file_id == record.id,
            ProjectDocument.status == "confirmed",
            Project.id.in_(ids),
            Project.owner_id == owner_id,
            Project.status == "active",
        )
        .first()
    )
    return found is None


def project_destinations(db: Session, owner_id: str | None) -> list[tuple[int, str, dict[str, Any]]]:
    """The owner's active project destinations as ``(id, name, config)``."""
    if not owner_id:
        return []
    rows = db.query(UserIntegration).filter(
        UserIntegration.owner_id == owner_id,
        UserIntegration.direction == IntegrationDirection.DESTINATION,
        UserIntegration.is_active.is_(True),
        ~everyday_destinations(),
    )
    result = []
    for row in rows.order_by(UserIntegration.id):
        try:
            cfg = json.loads(str(row.config or "{}"))
        except ValueError:
            continue
        if is_project_destination(cfg):
            result.append((int(row.id), str(row.name or row.integration_type), cfg))
    return result


def _plan(db: Session, owner_id: str, file_ids: list[int]) -> list[tuple[str, int, int]]:
    """``(path, destination id, file id)`` for every document that still has to go to a project destination."""
    targets = project_destinations(db, owner_id)
    if not targets or not file_ids:
        return []
    records = (
        db.query(FileRecord)
        .filter(
            FileRecord.id.in_(file_ids),
            FileRecord.owner_id == owner_id,
            FileRecord.superseded_by_id.is_(None),
            FileRecord.is_duplicate.is_(False),
        )
        .order_by(FileRecord.id.desc())
        .all()
    )
    jobs = []
    for record in records:
        for destination_id, _name, cfg in targets:
            if blocked(db, cfg, record, owner_id) or already_sent(db, int(record.id), destination_id):
                continue
            path = delivery_path_of(record)
            if path:
                jobs.append((path, destination_id, int(record.id)))
    return jobs


def queue_for_files(db: Session, owner_id: str | None, file_ids: list[int]) -> int:
    """Queue the extra copies of these documents; never raises. Safe to repeat."""
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    if not owner_id:
        return 0
    try:
        jobs = _plan(db, owner_id, file_ids)
        for path, destination_id, file_id in jobs:
            upload_to_user_integration.delay(path, destination_id, file_id)
        return len(jobs)
    except Exception as exc:  # noqa: BLE001 - the decision stays saved when queueing fails
        logger.warning("Could not queue copies for a project (%s)", type(exc).__name__)
        return 0


def earlier_documents(db: Session, project: Project) -> list[int]:
    """Documents of *project* that one of its destinations has not received, newest first."""
    ids = [
        int(i)
        for (i,) in db.query(ProjectDocument.file_id)
        .filter(ProjectDocument.project_id == project.id, ProjectDocument.status == "confirmed")
        .order_by(ProjectDocument.file_id.desc())
    ]
    return list(dict.fromkeys(file_id for _path, _dest, file_id in _plan(db, str(project.owner_id), ids)))
