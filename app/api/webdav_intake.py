"""WebDAV inbox for scan apps and scanners at ``/dav`` (#1737).

An app sees an empty network folder it can save to. Every file saved there becomes a document; nothing can be read
back, moved or deleted. Folders are accepted and have no meaning. An app that checks its upload afterwards finds the
file for 24 hours, by name and size only, and only its own.
"""

from __future__ import annotations

import json
import os
import posixpath
import uuid
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Annotated
from urllib.parse import quote
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app.api.intake import accept_document
from app.middleware.scan_app_auth import WEBDAV_ROOT
from app.middleware.upload_rate_limit import require_upload_rate_limit
from app.services.scan_apps import MAX_RECENT, Caller, DbSession, ScanCaller, recent_uploads, scan_caller

SOURCE = "webdav"
ALLOW = "OPTIONS, GET, HEAD, PROPFIND, MKCOL, PUT"
_FOLDER_TEXT = "This is the inbox of DocuElevate for scan apps and scanners. Save files here.\n"


def _dav_caller(request: Request) -> ScanCaller:
    """Return the caller; ask for user name and password the way WebDAV programs expect it."""
    try:
        return scan_caller(request)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            exc.headers = {"WWW-Authenticate": 'Basic realm="DocuElevate", charset="UTF-8"'}
        raise


DavCaller = Annotated[Caller, Depends(_dav_caller)]
router = APIRouter(prefix=WEBDAV_ROOT, include_in_schema=False)


@dataclass(frozen=True)
class _File:
    path: str
    size: int
    modified: datetime


def _clean(path: str) -> str:
    """Return *path* as an absolute path below the inbox, without ``..`` and double slashes."""
    return posixpath.normpath("/" + path.strip("/"))


def _is_junk(name: str) -> bool:
    """Return whether *name* is a helper file of an operating system and not a document."""
    return name.startswith((".", "~$")) or name.lower() in {"thumbs.db", "desktop.ini"}


def _recent_files(db: DbSession, caller: ScanCaller) -> dict[str, _File]:
    """Return the files this connection saved in the last 24 hours; for a path saved twice, the newest."""
    files: dict[str, _File] = {}
    for row in recent_uploads(db, caller, SOURCE).limit(MAX_RECENT):
        info = json.loads(str(row.metadata_json or "{}"))
        created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=timezone.utc)
        path = str(info.get("path", ""))
        files.setdefault(path, _File(path, int(info.get("size", 0)), created))
    return files


def _href(path: str, folder: bool) -> str:
    address = WEBDAV_ROOT + quote(path)
    return escape(address.rstrip("/") + "/" if folder else address)


def _entry(path: str, file: _File | None) -> str:
    """Return one ``response`` element: a file, or a folder when *file* is ``None``."""
    name = escape(posixpath.basename(path) or "DocuElevate")
    if file is None:
        props = "<D:resourcetype><D:collection/></D:resourcetype>"
    else:
        props = (
            "<D:resourcetype/>"
            f"<D:getcontentlength>{file.size}</D:getcontentlength>"
            f"<D:getlastmodified>{format_datetime(file.modified, usegmt=True)}</D:getlastmodified>"
        )
    return (
        f"<D:response><D:href>{_href(path, file is None)}</D:href><D:propstat><D:prop>"
        f"<D:displayname>{name}</D:displayname>{props}"
        "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
    )


def _multistatus(entries: Iterable[str]) -> Response:
    body = '<?xml version="1.0" encoding="utf-8"?>\n<D:multistatus xmlns:D="DAV:">' + "".join(entries)
    return Response(
        body + "</D:multistatus>", status_code=207, media_type="application/xml", headers={"Cache-Control": "no-store"}
    )


def _looks_like_file(path: str, raw: str) -> bool:
    return not raw.endswith("/") and bool(posixpath.splitext(path)[1])


@router.api_route("", methods=["OPTIONS", "GET", "HEAD", "PROPFIND", "MKCOL"])
@router.api_route("/{path:path}", methods=["OPTIONS", "GET", "HEAD", "PROPFIND", "MKCOL"])
def webdav_read(request: Request, caller: DavCaller, db: DbSession, path: str = "") -> Response:
    """Answer everything an app asks before and after it saves a file."""
    clean = _clean(path)
    if request.method == "OPTIONS":
        return Response(headers={"DAV": "1", "Allow": ALLOW, "MS-Author-Via": "DAV"})
    if request.method == "MKCOL":
        return Response(status_code=status.HTTP_201_CREATED)

    files = _recent_files(db, caller)
    found = files.get(clean)
    if found is None and _looks_like_file(clean, path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if request.method == "PROPFIND":
        if found is not None:
            return _multistatus([_entry(clean, found)])
        children = [] if request.headers.get("depth") == "0" else files.values()
        inside = [one for one in children if posixpath.dirname(one.path) == clean]
        return _multistatus([_entry(clean, None), *(_entry(one.path, one) for one in inside)])
    if found is None:
        return Response(_FOLDER_TEXT, media_type="text/plain")
    modified = {"Last-Modified": format_datetime(found.modified, usegmt=True)}
    if request.method == "HEAD":
        return Response(headers={"Content-Length": str(found.size), **modified})
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Files can be saved here, but not opened")


async def _counted(first: bytes, rest: AsyncIterator[bytes], size: list[int]) -> AsyncIterator[bytes]:
    size[0] += len(first)
    yield first
    async for chunk in rest:
        size[0] += len(chunk)
        yield chunk


@router.put("/{path:path}")
async def webdav_save(
    request: Request, path: str, caller: DavCaller, db: DbSession, _rate_ok: None = Depends(require_upload_rate_limit)
) -> Response:
    """Take a file in as a new document."""
    clean = _clean(path)
    name = posixpath.basename(clean)
    if not name or path.endswith("/"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A file name is required")
    if "content-range" in request.headers:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only whole files can be saved")

    announced = request.headers.get("content-length", "")
    chunks = aiter(request.stream())
    first = b""
    while not first and (chunk := await anext(chunks, None)) is not None:
        first = chunk
    if _is_junk(name) or (not first and announced in ("", "0")):
        # Some programs create an empty file first and save the content right after it.
        return Response(status_code=status.HTTP_201_CREATED)

    if not os.path.splitext(name)[1] and first.startswith(b"%PDF"):
        name += ".pdf"
    existed = clean in _recent_files(db, caller)
    size = [0]
    try:
        intake, _ = await accept_document(
            request,
            db,
            principal_id=caller.principal_id,
            owner_id=caller.owner_id,
            filename=name,
            content_type=request.headers.get("content-type"),
            chunks=_counted(first, chunks, size),
            source=caller.source(SOURCE),
            idempotency_key=f"{SOURCE}:{uuid.uuid4().hex}",
            expected_size=int(announced) if announced.isdigit() else None,
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_402_PAYMENT_REQUIRED:
            # WebDAV programs know "storage is full", but not "payment required".
            raise HTTPException(status_code=status.HTTP_507_INSUFFICIENT_STORAGE, detail=exc.detail) from exc
        raise
    intake.metadata_json = json.dumps({"path": clean, "size": size[0]})
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT if existed else status.HTTP_201_CREATED)
