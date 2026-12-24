"""The part of the Paperless-ngx API that scan apps need to upload, at ``/paperless`` (#1737).

An app gets ``https://<server>/paperless`` as its server address. It can check the connection, upload and follow the
upload. All lists are empty and nothing can be read: this is an inbox, not a copy of Paperless-ngx. Answers follow
version 3.6.3, for API version 10 and for the older format of the task list.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import AsyncIterator
from datetime import timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import func
from starlette.datastructures import UploadFile

from app.api.intake import accept_document
from app.config import settings
from app.middleware.scan_app_auth import PAPERLESS_ROOT
from app.middleware.upload_rate_limit import require_upload_rate_limit
from app.models import DocumentIntake, ProcessingLog
from app.services.scan_apps import (
    MAX_RECENT,
    Caller,
    DbSession,
    ScanCaller,
    password_opens_inbox,
    recent_uploads,
    require_enabled,
    scan_caller,
)

SOURCE = "paperless"
#: Newest API version answered here, and the Paperless-ngx version whose behaviour it follows. Apps compare both.
API_VERSION = 10
COMPATIBLE_WITH = "3.6.3"
_HEADERS = {"X-Api-Version": str(API_VERSION), "X-Version": COMPATIBLE_WITH, "Cache-Control": "no-store"}
#: Lists that apps load after signing in.
EMPTY_LISTS = (
    "correspondents",
    "custom_fields",
    "document_types",
    "documents",
    "groups",
    "saved_views",
    "storage_paths",
    "tags",
    "users",
)
#: Apps hide their upload button without ``add_document``.
_PERMISSIONS = [
    "add_document",
    "view_document",
    "view_tag",
    "view_correspondent",
    "view_documenttype",
    "view_storagepath",
    "view_customfield",
    "view_paperlesstask",
    "view_uisettings",
]


def requested_version(accept: str) -> int:
    """Return the API version named in an ``Accept`` header; raise 406 for one that does not exist yet."""
    found = re.search(r"version=(\d{1,4})", accept)
    version = int(found.group(1)) if found else API_VERSION
    if not 1 <= version <= API_VERSION:
        raise HTTPException(status_code=status.HTTP_406_NOT_ACCEPTABLE, detail='Invalid version in "Accept" header.')
    return version


def _paperless_caller(request: Request) -> ScanCaller:
    try:
        return scan_caller(request)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            exc.headers = {"WWW-Authenticate": "Token"}
        raise


def _version(request: Request) -> int:
    return requested_version(request.headers.get("accept", ""))


PaperlessCaller = Annotated[Caller, Depends(_paperless_caller)]
Version = Annotated[int, Depends(_version)]
router = APIRouter(prefix=f"{PAPERLESS_ROOT}/api", include_in_schema=False)


def _json(content: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status_code, headers=_HEADERS)


def _page(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {"count": len(results), "next": None, "previous": None, "all": [], "results": results}


@router.api_route("", methods=["GET", "HEAD"])
def root(request: Request, _caller: PaperlessCaller) -> Response:
    """List the addresses, like Paperless-ngx did up to version 2."""
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return _json({name: f"{base}{PAPERLESS_ROOT}/api/{name}/" for name in (*EMPTY_LISTS, "tasks")})


async def _credentials(request: Request) -> tuple[str, str]:
    """Return user name and password from a JSON or form body."""
    try:
        if "json" in request.headers.get("content-type", ""):
            data = await request.json()
            values = data if isinstance(data, dict) else {}
        else:
            async with request.form(max_files=0) as form:
                values = dict(form)
    except (ValueError, HTTPException):
        values = {}
    return str(values.get("username") or ""), str(values.get("password") or "").strip()


@router.post("/token")
async def token(request: Request, db: DbSession) -> Response:
    """Exchange the password for a token. Both are the same here, so that either way of signing in works."""
    require_enabled()
    _, password = await _credentials(request)
    if password and (not settings.auth_enabled or password_opens_inbox(db, password)):
        return _json({"token": password})
    return _json({"non_field_errors": ["Unable to log in with provided credentials."]}, status.HTTP_400_BAD_REQUEST)


@router.api_route("/profile", methods=["GET", "HEAD"])
def profile(_caller: PaperlessCaller) -> Response:
    """Answer the connection test. The person stays unnamed: an upload-only password must not reveal who they are."""
    return _json(
        {
            "email": "",
            "password": "",
            "first_name": "DocuElevate",
            "last_name": "",
            "auth_token": None,
            "social_accounts": [],
            "has_usable_password": False,
            "is_mfa_enabled": False,
        }
    )


@router.api_route("/ui_settings", methods=["GET", "HEAD"])
def ui_settings(_caller: PaperlessCaller) -> Response:
    """Tell an app that it may upload."""
    user = {"id": 1, "username": "DocuElevate", "is_staff": False, "is_superuser": False, "groups": []}
    return _json(
        {
            "user": user,
            "settings": {
                "update_checking": {"backend_setting": "default"},
                "version": COMPATIBLE_WITH,
                "app_title": "DocuElevate",
                "app_logo": None,
                "auditlog_enabled": False,
                "email_enabled": False,
            },
            "permissions": _PERMISSIONS,
        }
    )


@router.api_route("/remote_version", methods=["GET", "HEAD"])
def remote_version(_caller: PaperlessCaller) -> Response:
    """Never announce an update."""
    return _json({"version": COMPATIBLE_WITH, "update_available": False})


@router.api_route("/statistics", methods=["GET", "HEAD"])
def statistics(_caller: PaperlessCaller) -> Response:
    """Return an empty archive."""
    counts = ("tag_count", "correspondent_count", "document_type_count", "storage_path_count", "character_count")
    empty = {"documents_total": 0, "documents_inbox": None, "inbox_tag": None, "inbox_tags": None, "current_asn": 0}
    return _json({**empty, "document_file_type_counts": [], **dict.fromkeys(counts, 0)})


async def _file_chunks(file: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await file.read(64 * 1024):
        yield chunk


def _idempotency_key(caller: ScanCaller, sent: str | None) -> str:
    """Return a key for this upload. An app that repeats an upload can name it, so that it arrives only once."""
    if not sent:
        return f"{SOURCE}:{uuid.uuid4().hex}"
    return f"{SOURCE}:{hashlib.sha256(f'{caller.token_id}:{sent}'.encode()).hexdigest()}"


@router.post("/documents/post_document")
@router.post("/documents/{document_id}/update_version")
async def post_document(
    request: Request,
    caller: PaperlessCaller,
    db: DbSession,
    _rate_ok: None = Depends(require_upload_rate_limit),
) -> Response:
    """Take a file in as a new document and return the id of the task that processes it.

    Title, tags and everything else the app sends are ignored: DocuElevate finds them out itself. A new version of a
    document becomes a document of its own, because the app cannot know any document here.
    """
    async with request.form(max_files=1) as form:
        file = form.get("document")
        if not isinstance(file, UploadFile):
            return _json({"document": ["No file was submitted."]}, status.HTTP_400_BAD_REQUEST)
        key = _idempotency_key(caller, request.headers.get("x-idempotency-key"))
        for attempt in (key, _idempotency_key(caller, None)):
            intake, existed = await accept_document(
                request,
                db,
                principal_id=caller.principal_id,
                owner_id=caller.owner_id,
                filename=file.filename,
                content_type=file.content_type,
                chunks=_file_chunks(file),
                source=caller.source(SOURCE),
                idempotency_key=attempt,
            )
            if not (existed and intake.state == "failed"):
                break
    if not intake.task_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This upload is still running.")
    return _json(str(intake.task_id))


def _task_states(db: DbSession, task_ids: list[str]) -> dict[str, tuple[str, int | None]]:
    """Return state and document per task. ``success`` means that the document has arrived in DocuElevate."""
    rows = (
        db.query(
            ProcessingLog.task_id,
            func.max(ProcessingLog.file_id),
            func.count(ProcessingLog.id).filter(ProcessingLog.status == "failure"),
        )
        .filter(ProcessingLog.task_id.in_(task_ids))
        .group_by(ProcessingLog.task_id)
    )
    states: dict[str, tuple[str, int | None]] = {}
    for task_id, file_id, failures in rows:
        states[task_id] = ("success" if file_id else "failure" if failures else "started", file_id)
    return states


def _task(intake: DocumentIntake, state: str, document_id: int | None, version: int) -> dict[str, Any]:
    done = state in ("success", "failure")
    at = intake.created_at if intake.created_at.tzinfo else intake.created_at.replace(tzinfo=timezone.utc)
    created = at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    message = f"Success. New document id {document_id} created" if document_id else None
    if state == "failure":
        message = "The file could not be processed."
    common = {
        "id": intake.id,
        "task_id": intake.task_id,
        "date_created": created,
        "date_done": created if done else None,
        "acknowledged": False,
        "owner": 1,
    }
    if version < 10:
        return {
            **common,
            "task_name": "consume_file",
            "task_file_name": intake.original_filename,
            "type": "manual_task",
            "status": state.upper(),
            "result": message,
            "related_document": document_id,
            "duplicate_documents": [],
        }
    result = {"document_id": document_id} if document_id else {"error_message": message} if message else None
    return {
        **common,
        "task_type": "consume_file",
        "task_type_display": "Consume File",
        "trigger_source": "api_upload",
        "trigger_source_display": "API Upload",
        "status": state,
        "status_display": state.capitalize(),
        "date_started": created if state != "pending" else None,
        "duration_seconds": None,
        "wait_time_seconds": None,
        "input_data": {"filename": intake.original_filename},
        "result_data": result,
        "related_document_ids": [document_id] if document_id else [],
    }


def _tasks(db: DbSession, intakes: list[DocumentIntake], version: int) -> list[dict[str, Any]]:
    states = _task_states(db, [str(one.task_id) for one in intakes])
    return [_task(one, *states.get(str(one.task_id), ("pending", None)), version) for one in intakes]


@router.api_route("/tasks", methods=["GET", "HEAD"])
def tasks(caller: PaperlessCaller, db: DbSession, version: Version, task_id: str | None = None) -> Response:
    """Return what happened to the uploads this connection made in the last 24 hours."""
    query = recent_uploads(db, caller, SOURCE)
    if task_id:
        query = query.filter(DocumentIntake.task_id == task_id)
    found = _tasks(db, query.limit(MAX_RECENT).all(), version)
    return _json(found if version < 10 else _page(found))


@router.post("/tasks/acknowledge")
@router.post("/acknowledge_tasks")
async def acknowledge(request: Request, _caller: PaperlessCaller) -> Response:
    """Accept that the app hides finished uploads; it keeps that list itself."""
    try:
        wanted = (await request.json()).get("tasks")
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        wanted = None
    return _json({"result": len(wanted) if isinstance(wanted, list) else 0})


@router.api_route("/tasks/{number}", methods=["GET", "HEAD"])
def one_task(number: int, caller: PaperlessCaller, db: DbSession, version: Version) -> Response:
    """Return one upload of this connection."""
    found = recent_uploads(db, caller, SOURCE).filter(DocumentIntake.id == number).first()
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    return _json(_tasks(db, [found], version)[0])


@router.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
def everything_else(path: str, request: Request, _caller: PaperlessCaller, _version: Version) -> Response:
    """Return the empty lists; refuse what this inbox cannot do."""
    if path not in EMPTY_LISTS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    if request.method not in ("GET", "HEAD"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Documents can only be uploaded here.")
    return _json(_page([]))
