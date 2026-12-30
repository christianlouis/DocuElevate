"""See, open and use again every version of a document (#2085)."""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.api.document_splits import _cached_thumbnail
from app.api.files import _editable_file, _metadata_locale
from app.auth import require_login
from app.database import get_db
from app.models import DocumentVersion, FileRecord
from app.services import document_history as history
from app.services import proof_package
from app.tasks.correct_text import refresh_search_of
from app.tasks.signed_letters import replace_signed_copy
from app.utils import text_layer_backfill as copies
from app.utils.agent_access import require_content
from app.utils.document_versions import stored_file
from app.utils.file_status import get_files_processing_status
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import translate
from app.utils.page_turns import PageTurnError, count_pages
from app.utils.preview_media import safe_preview_media_type
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, has_file_role
from app.utils.version_stamp import write_package

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/files/{file_id}/versions", tags=["files"])
DbSession = Annotated[Session, Depends(get_db)]


def _refuse(request: Request, status_code: int, reason: str) -> HTTPException:
    return HTTPException(status_code, translate(f"versions.error_{reason}", _metadata_locale(request)))


def _readable(request: Request, db: Session, file_id: int) -> FileRecord:
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        raise _refuse(request, 404, "not_found")
    require_content(request, record)
    return record


def _kept(request: Request, db: Session, file_id: int, number: int) -> tuple[FileRecord, DocumentVersion, str]:
    record = _readable(request, db, file_id)
    row = db.query(DocumentVersion).filter_by(file_id=file_id, number=number).first()
    path = stored_file(str(row.path)) if row is not None and row.path else None
    if row is None or path is None:
        raise _refuse(request, 404, "gone")
    return record, row, str(path)


def _file_name(request: Request, record: FileRecord, number: int, path: str) -> str:
    name = sanitize_filename(str(record.original_filename or "document"))
    if not number:
        return name
    stem = name.rsplit(".", 1)[0]
    return f"{stem} ({history.version_name(number, _metadata_locale(request))}).{path.rsplit('.', 1)[-1]}"


@router.get("", summary="Original and versions of a document")
@require_login
def list_versions(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Return the received file first, then every version with what was done, and where the pages came from."""
    record = _readable(request, db, file_id)
    user_id = get_current_owner_id(request)
    can_edit = has_file_role(record, user_id, db, minimum_role="editor")
    locale = _metadata_locale(request)
    return {
        "versions": history.entries(db, record, user_id, locale, can_edit=can_edit),
        "sources": history.sources(db, record, user_id, locale),
        "made": history.letters_of(db, record, user_id, locale),
    }


@router.get("/proof", summary="Download the proof of a document")
@require_login
def get_proof(
    request: Request,
    file_id: int,
    db: DbSession,
    every: Annotated[bool, Query(description="Put in all versions, not only the received and the present one")] = False,
    sources: Annotated[
        bool, Query(description="Put in the scan or the documents the pages came from, as far as you may see them")
    ] = False,
) -> FileResponse:
    """Return a ZIP file that shows somebody without DocuElevate what was received, when, and what was changed.

    It holds the files, their time stamps with the certificates, a readable PDF and the commands to check it all. Every
    file is checked while it is packed; when one is not what was noted, the answer is 409 and names it.
    """
    record = _readable(request, db, file_id)
    user_id = get_current_owner_id(request)
    if sources:
        for source in history.sources_of(db, file_id):
            if (origin := history.visible_source(db, source, user_id)) is not None:
                require_content(request, origin)
    locale = _metadata_locale(request)
    try:
        package = proof_package.build(db, record, user_id, locale, every=every, sources=sources)
    except proof_package.NothingToProve:
        raise _refuse(request, 404, "no_proof") from None
    except proof_package.Damaged as problem:
        logger.error("No proof for document %s, damaged: %s", file_id, problem)
        detail = translate("proof.damaged", locale, names=", ".join(problem.names))
        raise HTTPException(409, detail) from None
    name = sanitize_filename(str(record.original_filename or "document")).rsplit(".", 1)[0]
    return FileResponse(
        path=package,
        media_type="application/zip",
        filename=f"{name} ({translate('proof.title', locale)}).zip",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
        background=BackgroundTask(package.unlink, missing_ok=True),
    )


@router.get("/{number}/file", summary="Open or download one version")
@require_login
def get_version_file(
    request: Request,
    file_id: int,
    number: int,
    db: DbSession,
    download: Annotated[bool, Query(description="Send it as an attachment")] = False,
) -> FileResponse:
    """Return the file of one version, byte for byte as it was kept."""
    record, row, path = _kept(request, db, file_id, number)
    name = _file_name(request, record, number, path)
    return FileResponse(
        path=path,
        media_type=str(row.media_type) if download else safe_preview_media_type(str(row.media_type), path),
        filename=name,
        content_disposition_type="attachment" if download else "inline",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
    )


@router.get("/{number}/proof", summary="Download one version with its time stamp")
@require_login
def get_version_proof(request: Request, file_id: int, number: int, db: DbSession) -> FileResponse:
    """Return a ZIP file with the version, the record of how it was made, and the time stamp on that record.

    Everything is checked first. There is no download when the file or its history does not fit the stamp.
    """
    record, row, path = _kept(request, db, file_id, number)
    name = _file_name(request, record, number, path)
    package = write_package(db, row, name)
    if package is None:
        raise _refuse(request, 404, "no_proof")
    return FileResponse(
        path=package,
        media_type="application/zip",
        filename=f"{name.rsplit('.', 1)[0]}.zip",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
        background=BackgroundTask(package.unlink, missing_ok=True),
    )


@router.get("/{number}/pages", summary="Number of pages of one version")
@require_login
def get_version_pages(request: Request, file_id: int, number: int, db: DbSession) -> dict[str, int]:
    """Return how many pages a version has; a picture has one."""
    _, row, path = _kept(request, db, file_id, number)
    if row.media_type != history.PDF:
        return {"pages": 1}
    try:
        return {"pages": count_pages(path)}
    except PageTurnError:
        raise _refuse(request, 409, "unreadable") from None


@router.get("/{number}/pages/{page}", summary="Picture of one page of one version")
@require_login
async def get_version_page(
    request: Request,
    file_id: int,
    number: int,
    page: int,
    db: DbSession,
    width: Annotated[int, Query(ge=60, le=2400)] = 900,
) -> Response:
    """Return one page of a PDF version as a PNG."""
    _, row, path = _kept(request, db, file_id, number)
    pdf = row.media_type == history.PDF
    # Give the connection back before the slow part, as for the other page pictures.
    db.close()
    image = await run_in_threadpool(_cached_thumbnail, file_id, path, page, width) if pdf and page > 0 else None
    if image is None:
        raise _refuse(request, 404, "gone")
    # The file of a version never changes.
    return Response(image, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


def _use(request: Request, db: Session, file_id: int, number: int) -> dict[str, Any]:
    record = _editable_file(request, file_id, db)
    require_content(request, record)
    if get_files_processing_status(db, [file_id])[file_id]["status"] == "processing":
        raise _refuse(request, 409, "busy")
    corrected = record.text_corrections
    try:
        history.use_again(db, record, number, get_current_owner_id(request))
    except history.HistoryError as error:
        db.rollback()
        raise _refuse(request, 409, error.reason) from None
    text_changed = record.text_corrections != corrected
    db.commit()
    logger.info("Earlier version used again: file_id=%s version=%s", file_id, number)
    message = None
    try:
        if text_changed:
            refresh_search_of.delay(file_id)
        for integration_id in copies.open_destinations(file_id):
            replace_signed_copy.delay(file_id, integration_id)
    except Exception as exc:
        logger.error("Could not queue the copies of file %s (%s)", file_id, type(exc).__name__)
        message = translate("versions.copies_failed", _metadata_locale(request))
    return {"status": "done", "file_id": file_id, "message": message}


@router.post("/{number}/use", summary="Use an earlier version again")
@require_login
async def use_version(request: Request, file_id: int, number: int, db: DbSession) -> dict[str, Any]:
    """Make a new version with the content of an earlier one and replace the copies at the destinations."""
    return await run_in_threadpool(_use, request, db, file_id, number)
