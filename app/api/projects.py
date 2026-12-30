"""Projects (#1564): confirm suggested ones, add own ones, and say which documents belong to them.

Every endpoint works on the caller's own projects and own documents only.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import FileRecord, Project, ProjectDocument, ProjectIdentifier
from app.tasks.agent_sidecar import queue_context_mirror, queue_sidecar_refresh
from app.tasks.projects import queue_match, queue_suggestions
from app.tasks.tax_review import queue_tax_sorting
from app.utils.project_delivery import PROJECTS_KEY, SLICE, earlier_documents, project_destinations, queue_for_files
from app.utils.projects import (
    PROPERTY_KINDS,
    STATUSES,
    ProjectError,
    add_mark,
    create_project,
    decide,
    is_trusted,
    marks_of,
    own_documents,
    projects_of,
    reasons_of,
    rename_project,
    set_address,
)
from app.utils.protection import document_date
from app.utils.user_scope import apply_owner_filter, get_current_owner_id

logger = logging.getLogger(__name__)

router = APIRouter(tags=["projects"])

DbSession = Annotated[Session, Depends(get_db)]
Kind = Literal["rental", "own_use", "association", "other"]
MarkKind = Literal["address", "name", "person", "sender", "number"]


class MarkBody(BaseModel):
    """A mark that identifies documents of the project."""

    model_config = ConfigDict(extra="forbid")

    kind: MarkKind
    value: str = Field(min_length=1, max_length=200)


class ProjectBody(BaseModel):
    """A new project."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    kind: Kind = "other"
    address: str = Field(default="", max_length=300)
    description: str = Field(default="", max_length=2000)
    marks: list[MarkBody] = Field(default_factory=list, max_length=20)


class ProjectPatch(BaseModel):
    """Fields to change; a field left out keeps its value."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    kind: Kind | None = None
    address: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=2000)
    status: Literal["active", "archived", "dismissed"] | None = None


class DecisionBody(BaseModel):
    """Documents that belong to the project or do not. ``all_suggested`` stands for every open suggestion."""

    model_config = ConfigDict(extra="forbid")

    file_ids: list[int] = Field(default_factory=list, max_length=500)
    all_suggested: bool = False
    belongs: bool = True


def _owner(request: Request) -> str:
    owner = get_current_owner_id(request)
    if not owner:
        raise HTTPException(status_code=401, detail="Not signed in")
    return owner


def _get(db: Session, request: Request, project_id: int) -> Project:
    project = db.query(Project).filter(Project.id == project_id, Project.owner_id == _owner(request)).first()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def _visible_files(db: Session, request: Request):
    """The caller's own documents; level E does not exist for agents (#1577)."""
    return apply_owner_filter(own_documents(db, _owner(request)), request)


def _counts(db: Session, request: Request, ids: list[int]) -> dict[tuple[int, str], int]:
    if not ids:
        return {}
    rows = (
        _visible_files(db, request)
        .join(ProjectDocument, ProjectDocument.file_id == FileRecord.id)
        .filter(ProjectDocument.project_id.in_(ids))
        .with_entities(ProjectDocument.project_id, ProjectDocument.status, func.count())
        .group_by(ProjectDocument.project_id, ProjectDocument.status)
    )
    return {(int(pid), str(status)): int(count) for pid, status, count in rows}


def _to_dict(
    project: Project,
    marks: list[ProjectIdentifier],
    counts: dict[tuple[int, str], int],
    destinations: list[tuple[int, str, dict[str, Any]]],
) -> dict[str, Any]:
    return {
        "id": project.id,
        "name": project.name,
        "kind": project.kind,
        "address": project.address or "",
        "description": project.description or "",
        "status": project.status,
        "documents": counts.get((int(project.id), "confirmed"), 0),
        "suggested_documents": counts.get((int(project.id), "suggested"), 0),
        "marks": [
            {"id": m.id, "kind": m.kind, "value": m.value, "source": m.source, "automatic": is_trusted(m)}
            for m in marks
        ],
        "destinations": [name for _id, name, cfg in destinations if project.id in (cfg.get(PROJECTS_KEY) or [])],
    }


def _one(db: Session, request: Request, project: Project) -> dict[str, Any]:
    pid = int(project.id)
    return _to_dict(
        project,
        marks_of(db, [pid])[pid],
        _counts(db, request, [pid]),
        project_destinations(db, str(project.owner_id)),
    )


def _refused(db: Session, exc: ProjectError) -> HTTPException:
    db.rollback()
    return HTTPException(status_code=422, detail=str(exc))


@router.get("/projects")
@require_login
def list_projects(request: Request, db: DbSession, status: str = "open") -> dict[str, Any]:
    """List the caller's projects (``open`` = suggested and active)."""
    if status not in (*STATUSES, "open", "all"):
        raise HTTPException(status_code=422, detail="Unknown status")
    wanted = {"open": ("suggested", "active"), "all": ("suggested", "active", "archived")}.get(status, (status,))
    projects = projects_of(db, _owner(request), *wanted)
    ids = [int(p.id) for p in projects]
    marks, counts = marks_of(db, ids), _counts(db, request, ids)
    destinations = project_destinations(db, _owner(request))
    return {"projects": [_to_dict(p, marks[int(p.id)], counts, destinations) for p in projects]}


@router.post("/projects", status_code=201)
@require_login
def add_project(request: Request, body: ProjectBody, db: DbSession) -> dict[str, Any]:
    """Create a project by hand and look for its documents."""
    try:
        project = create_project(
            db, _owner(request), body.name, kind=body.kind, address=body.address, description=body.description
        )
        for mark in body.marks:
            add_mark(db, project, mark.kind, mark.value)
    except ProjectError as exc:
        raise _refused(db, exc) from None
    db.commit()
    _changed(project, search=True)
    return _one(db, request, project)


def _changed(project: Project, *, search: bool, was_property: bool = False) -> None:
    """Start what follows from a change: the search for documents and the companion file ``Kontext.md``."""
    if search and project.status == "active":
        queue_match(int(project.id))
    if was_property or project.kind in PROPERTY_KINDS:
        queue_context_mirror(str(project.owner_id))
        queue_tax_sorting(str(project.owner_id))


@router.post("/projects/search", status_code=202)
@require_login
def search_projects(request: Request) -> dict[str, bool]:
    """Look through the caller's documents for new projects to suggest."""
    return {"queued": queue_suggestions(_owner(request))}


@router.patch("/projects/{project_id}")
@require_login
def update_project(request: Request, project_id: int, body: ProjectPatch, db: DbSession) -> dict[str, Any]:
    """Confirm a suggested project (``active``), refuse it (``dismissed``), archive or edit a project."""
    project = _get(db, request, project_id)
    before = (project.status, project.address, project.name)
    was_property = project.kind in PROPERTY_KINDS
    data = body.model_dump(exclude_unset=True, exclude_none=True)
    if data.get("status") == "dismissed" and project.status not in ("suggested", "dismissed"):
        raise HTTPException(status_code=422, detail="Only a suggested project can be refused")
    try:
        if "name" in data:
            data["name"] = " ".join(data["name"].split())
            if not data["name"]:
                raise ProjectError("A project needs a name")
            rename_project(db, project, data["name"])
        for key in ("kind", "status"):
            if key in data:
                setattr(project, key, data[key])
        if "description" in data:
            project.description = data["description"].strip() or None
        if "address" in data:
            set_address(db, project, data["address"])
    except ProjectError as exc:
        raise _refused(db, exc) from None
    db.commit()
    changed = before != (project.status, project.address, project.name)
    _changed(project, search=changed, was_property=was_property)
    if changed and "active" in (before[0], project.status):
        # The project's name is in the companion files of its documents.
        _refresh(db, _linked_ids(db, project_id, "confirmed"))
    return _one(db, request, project)


def _linked_ids(db: Session, project_id: int, status: str) -> list[int]:
    rows = db.query(ProjectDocument.file_id).filter(
        ProjectDocument.project_id == project_id, ProjectDocument.status == status
    )
    return [int(fid) for (fid,) in rows.order_by(ProjectDocument.file_id.desc()).limit(500)]


def _refresh(db: Session, file_ids: list[int]) -> None:
    for file_id in file_ids:
        queue_sidecar_refresh(file_id, db, index=False)


@router.post("/projects/{project_id}/marks", status_code=201)
@require_login
def create_mark(request: Request, project_id: int, body: MarkBody, db: DbSession) -> dict[str, Any]:
    """Add a mark and look for documents that carry it."""
    project = _get(db, request, project_id)
    try:
        add_mark(db, project, body.kind, body.value)
    except ProjectError as exc:
        raise _refused(db, exc) from None
    db.commit()
    _changed(project, search=True)
    return _one(db, request, project)


@router.delete("/projects/{project_id}/marks/{mark_id}")
@require_login
def delete_mark(request: Request, project_id: int, mark_id: int, db: DbSession) -> dict[str, Any]:
    """Remove a mark. Documents that are already in the project stay there."""
    project = _get(db, request, project_id)
    marks = db.query(ProjectIdentifier).filter(
        ProjectIdentifier.project_id == project.id, ProjectIdentifier.id == mark_id
    )
    if not marks.delete():
        raise HTTPException(status_code=404, detail="Mark not found")
    db.commit()
    return _one(db, request, project)


@router.get("/projects/{project_id}/documents")
@require_login
def list_documents(
    request: Request,
    project_id: int,
    db: DbSession,
    status: Literal["suggested", "confirmed", "rejected"] = "confirmed",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 25,
) -> dict[str, Any]:
    """List the documents of a project, newest first, with the marks that led to them."""
    project = _get(db, request, project_id)
    query = (
        _visible_files(db, request)
        .join(ProjectDocument, ProjectDocument.file_id == FileRecord.id)
        .filter(ProjectDocument.project_id == project.id, ProjectDocument.status == status)
    )
    total = query.count()
    rows = (
        query.with_entities(FileRecord, ProjectDocument)
        .order_by(FileRecord.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    return {"total": total, "page": page, "documents": [_document(record, row) for record, row in rows]}


def _document(record: FileRecord, row: ProjectDocument) -> dict[str, Any]:
    found = document_date(record)
    return {
        "id": record.id,
        "title": record.document_title or record.original_filename or "",
        "date": found.isoformat() if found else None,
        "status": row.status,
        "source": row.source,
        "reasons": reasons_of(row),
    }


@router.post("/projects/{project_id}/documents")
@require_login
def decide_documents(request: Request, project_id: int, body: DecisionBody, db: DbSession) -> dict[str, Any]:
    """Say that documents belong to the project or do not. DocuElevate learns the marks from it."""
    project = _get(db, request, project_id)
    if project.status not in ("active", "suggested"):
        raise HTTPException(status_code=409, detail="The project is archived")
    if body.all_suggested == bool(body.file_ids):
        raise HTTPException(status_code=422, detail="Name the documents or choose all suggested ones")
    ids = _linked_ids(db, project_id, "suggested") if body.all_suggested else list(dict.fromkeys(body.file_ids))
    records = _visible_files(db, request).filter(FileRecord.id.in_(ids)).all() if ids else []
    if not body.all_suggested and len(records) != len(ids):
        raise HTTPException(status_code=404, detail="Document not found")
    changed = decide(db, project, records, confirm=body.belongs)
    db.commit()
    if project.status == "active":
        _refresh(db, changed)
        if body.belongs:
            queue_for_files(db, str(project.owner_id), changed)
    return _one(db, request, project) | {"changed": len(changed)}


class DeliverBody(BaseModel):
    """Send documents that were in the project before it had a destination."""

    model_config = ConfigDict(extra="forbid")

    apply: bool = False


@router.post("/projects/{project_id}/deliver")
@require_login
def deliver_documents(request: Request, project_id: int, body: DeliverBody, db: DbSession) -> dict[str, Any]:
    """Count (dry run) or send the documents the project's own destinations have not received yet.

    One call sends the newest ``slice`` documents; call again for the next ones.
    """
    project = _get(db, request, project_id)
    if project.status != "active":
        raise HTTPException(status_code=409, detail="The project is not active")
    waiting = earlier_documents(db, project)
    if body.apply:
        queue_for_files(db, str(project.owner_id), waiting[:SLICE])
    return {
        "documents": len(waiting),
        "queued": min(len(waiting), SLICE) if body.apply else 0,
        "slice": SLICE,
        "dry_run": not body.apply,
    }


@router.get("/files/{file_id}/projects")
@require_login
def projects_of_document(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """The projects of one own document, and the active projects it could be added to."""
    record = _visible_files(db, request).filter(FileRecord.id == file_id).first()
    if record is None:
        raise HTTPException(status_code=404, detail="Document not found")
    active = projects_of(db, _owner(request))
    rows = {
        int(row.project_id): row for row in db.query(ProjectDocument).filter(ProjectDocument.file_id == file_id).all()
    }
    linked = [
        {"id": p.id, "name": p.name, "status": rows[int(p.id)].status, "reasons": reasons_of(rows[int(p.id)])}
        for p in active
        if int(p.id) in rows and rows[int(p.id)].status != "rejected"
    ]
    shown = {p["id"] for p in linked}
    return {"projects": linked, "available": [{"id": p.id, "name": p.name} for p in active if p.id not in shown]}
