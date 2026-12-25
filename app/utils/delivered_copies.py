"""Replace a file at a storage destination, only where it is still exactly the one DocuElevate delivered.

Nothing here creates a file. A copy that is gone, was moved or was changed at the destination is left alone, and
destinations that cannot replace a file (mail, webhooks, iCloud) are reported instead of served a second time.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import urllib.parse
from pathlib import Path
from typing import Any

import requests
from defusedxml import ElementTree

from app.models import IntegrationType
from app.utils import destination_cleanup as cleanup

logger = logging.getLogger(__name__)

_TIMEOUT = 60

#: The copy at the destination is the new file now.
REPLACED = "replaced"
#: No copy with this name where DocuElevate delivers it.
MISSING = "missing"
#: There is a copy, but it is not the file DocuElevate delivered (edited there, or an older version).
CHANGED = "changed"
#: The new file is larger than the destination accepts.
TOO_LARGE = "too_large"
#: Paperless reads scans itself and keeps its own searchable version.
OWN_TEXT = "own_text"
#: This kind of destination cannot replace a file.
NOT_POSSIBLE = "not_possible"


def _md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _dropbox_hash(path: Path) -> str:
    """Return Dropbox's ``content_hash``: the SHA-256 over the SHA-256 of every 4 MiB block."""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(hashlib.sha256(block).digest())
    return digest.hexdigest()


def _compare(found: Any, old: Any, new: Any) -> str | None:
    """Return a final result, or ``None`` when the delivered copy is there and has to be replaced."""
    if found is None:
        return MISSING
    if found == new:
        return REPLACED
    return None if found == old else CHANGED


# Each of these returns what the destination says about the file at the delivery path: a hash where the service has
# one, otherwise the size. ``None`` means that there is no such file.


def _seen_dropbox(cfg: dict[str, Any], creds: dict[str, Any], name: str) -> str | None:
    import dropbox

    handler = cleanup.DropboxHandler(cfg, creds)
    try:
        found = handler._client().files_get_metadata(f"{handler._folder()}/{name}")
    except dropbox.exceptions.ApiError as exc:
        if exc.error.is_path() and exc.error.get_path().is_not_found():
            return None
        raise
    return found.content_hash if isinstance(found, dropbox.files.FileMetadata) else None


def _seen_s3(cfg: dict[str, Any], creds: dict[str, Any], name: str) -> int | None:
    from botocore.exceptions import ClientError

    handler = cleanup.S3Handler(cfg, creds)
    try:
        return handler._client().head_object(Bucket=cfg["bucket"], Key=handler._prefix() + name)["ContentLength"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise


def _seen_onedrive(cfg: dict[str, Any], creds: dict[str, Any], name: str) -> int | None:
    handler = cleanup.OneDriveHandler(cfg, creds)
    folder = (cfg.get("folder_path") or "").strip("/")
    path = "/".join(urllib.parse.quote(part) for part in [*folder.split("/"), name] if part)
    response = requests.get(
        f"{handler.graph}/me/drive/root:/{path}?$select=id,size", headers=handler._headers(), timeout=_TIMEOUT
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return int(response.json()["size"])


def _seen_webdav(cfg: dict[str, Any], creds: dict[str, Any], name: str) -> int | None:
    from app.tasks.upload_to_user_integration import webdav_address

    response = requests.request(
        "PROPFIND",
        webdav_address(cfg, name),
        auth=(creds.get("username") or "", creds.get("password") or ""),
        headers={"Depth": "0"},
        verify=cfg.get("verify_ssl", True),
        timeout=_TIMEOUT,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    size = ElementTree.fromstring(response.content).findtext(".//{DAV:}getcontentlength")
    return int(size) if size else None


def _seen_sftp(cfg: dict[str, Any], creds: dict[str, Any], name: str) -> int | None:
    from app.utils.sftp_client import connect_sftp

    ssh = connect_sftp(cfg, creds)
    try:
        folder = (cfg.get("folder") or "").rstrip("/")
        return ssh.open_sftp().stat(f"{folder}/{name}" if cfg.get("folder") else name).st_size
    except FileNotFoundError:
        return None
    finally:
        ssh.close()


#: Services where an upload to the same path replaces the file. The second entry reads the matching value locally.
_BY_PATH: dict[str, tuple[Any, Any]] = {
    IntegrationType.DROPBOX: (_seen_dropbox, _dropbox_hash),
    IntegrationType.S3: (_seen_s3, os.path.getsize),
    IntegrationType.ONEDRIVE: (_seen_onedrive, os.path.getsize),
    IntegrationType.WEBDAV: (_seen_webdav, os.path.getsize),
    IntegrationType.NEXTCLOUD: (_seen_webdav, os.path.getsize),
    IntegrationType.SFTP: (_seen_sftp, os.path.getsize),
}


def _replace_by_path(itype: str, cfg: dict[str, Any], creds: dict[str, Any], old: Path, new: Path) -> str:
    from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

    seen, local = _BY_PATH[itype]
    old_value, new_value = local(old), local(new)
    result = _compare(seen(cfg, creds, new.name), old_value, new_value)
    if result is not None:
        return result
    _UPLOAD_HANDLERS[itype](str(new), cfg, creds, "text-layer")
    if _compare(seen(cfg, creds, new.name), old_value, new_value) != REPLACED:
        raise RuntimeError(f"{itype} does not show the replaced file yet")
    return REPLACED


def _replace_in_google_drive(cfg: dict[str, Any], creds: dict[str, Any], old: Path, new: Path, link: str | None) -> str:
    """Give the file in Google Drive new content. Its id, links, name and folder stay."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    files = cleanup.GoogleDriveHandler(cfg, creds)._service().files()
    fields = "id,md5Checksum,trashed"
    found: list[dict[str, Any]] = []
    match = re.search(r"/d/([\w-]+)", link or "")
    if match:
        try:
            found = [files.get(fileId=match.group(1), fields=fields, supportsAllDrives=True).execute()]
        except HttpError as exc:
            if exc.resp.status != 404:
                raise
    if not found:
        name = new.name.replace("\\", "\\\\").replace("'", "\\'")
        folder = cfg.get("folder_id") or "root"
        answer = files.list(
            q=f"name = '{name}' and '{folder}' in parents and trashed = false",
            fields=f"files({fields})",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        found = answer.get("files", [])
    found = [item for item in found if not item.get("trashed")]
    old_value, new_value = _md5(old), _md5(new)
    results = [_compare(item.get("md5Checksum"), old_value, new_value) for item in found]
    for item, result in zip(found, results, strict=True):
        if result is None:
            media = MediaFileUpload(str(new), mimetype="application/pdf", resumable=True)
            done = files.update(
                fileId=item["id"], media_body=media, fields="id,md5Checksum", supportsAllDrives=True
            ).execute()
            if done.get("md5Checksum") != new_value:
                raise RuntimeError("Google Drive does not show the replaced file yet")
    if not found:
        return MISSING
    return REPLACED if None in results or REPLACED in results else CHANGED


def _notion_pages(
    handler: Any, cfg: dict[str, Any], creds: dict[str, Any], name: str, ai_metadata: str | None
) -> list[str]:
    """Return the ids of the Notion pages that carry the title DocuElevate gave this document."""
    from app.tasks.upload_to_notion import _resolve_data_source, _title_property

    source = _resolve_data_source(creds.get("api_token") or "", cfg)
    schema = handler._request("GET", f"/v1/data_sources/{source}")
    schema.raise_for_status()
    prop = _title_property(schema.json().get("properties") or {}, cfg.get("title_property"))
    pages: list[str] = []
    for title in dict.fromkeys([cleanup._title_of(ai_metadata), name]):
        if not title:
            continue
        body = {"page_size": 100, "filter": {"property": prop, "title": {"equals": title[:200]}}}
        answer = handler._request("POST", f"/v1/data_sources/{source}/query", json=body)
        answer.raise_for_status()
        pages += [page["id"] for page in answer.json().get("results", []) if not page.get("in_trash")]
    return list(dict.fromkeys(pages))


def _notion_size(block: dict[str, Any]) -> int | None:
    url = (block["file"].get("file") or {}).get("url")
    if not url:
        return None
    with requests.get(url, stream=True, timeout=_TIMEOUT, headers={"Accept-Encoding": "identity"}) as response:
        response.raise_for_status()
        return int(response.headers.get("Content-Length") or 0) or None


def _replace_in_notion(
    cfg: dict[str, Any], creds: dict[str, Any], old: Path, new: Path, link: str | None, ai_metadata: str | None
) -> str:
    """Give the file block on the existing Notion page the new file. No page is created."""
    from app.tasks.upload_to_notion import _upload_pdf, _workspace_upload_limit

    token = creds.get("api_token") or ""
    handler = cleanup.NotionHandler(cfg, creds)
    match = re.search(r"([0-9a-f]{32})(?:[?#]|$)", link or "")
    pages = [match.group(1)] if match else _notion_pages(handler, cfg, creds, new.name, ai_metadata)
    old_size, new_size = os.path.getsize(old), os.path.getsize(new)
    results: list[str] = []
    for page in pages:
        answer = handler._request("GET", f"/v1/blocks/{page}/children?page_size=100")
        if answer.status_code == 404:
            continue
        answer.raise_for_status()
        blocks = [block for block in answer.json().get("results", []) if block.get("type") == "file"]
        for block in blocks:
            if block["file"].get("name") != new.name:
                # Too large documents were delivered in parts, named "… (1 of 3).pdf".
                if (block["file"].get("name") or "").startswith(f"{new.stem} (1 of "):
                    results.append(TOO_LARGE)
                continue
            result = _compare(_notion_size(block) or -1, old_size, new_size)
            if result is None and new_size > _workspace_upload_limit(token):
                result = TOO_LARGE
            if result is None:
                upload = _upload_pdf(token, str(new))
                changed = handler._request(
                    "PATCH", f"/v1/blocks/{block['id']}", json={"file": {"file_upload": {"id": upload}}}
                )
                changed.raise_for_status()
                result = REPLACED
            elif result == CHANGED and old_size > _workspace_upload_limit(token):
                result = TOO_LARGE  # Notion got a smaller copy at the time.
            results.append(result)
    for result in (REPLACED, TOO_LARGE, CHANGED):
        if result in results:
            return result
    return MISSING


def _look_in_paperless(cfg: dict[str, Any], creds: dict[str, Any], old: Path) -> str:
    """Tell whether Paperless already has its own searchable version of the document. Nothing is sent."""
    from app.tasks.upload_to_paperless import find_existing_document

    host = (cfg.get("host") or cfg.get("url") or "").rstrip("/")
    headers = {"Authorization": f"Token {creds.get('api_token') or ''}"}
    document = find_existing_document(host, headers, str(old))
    if document is None:
        return MISSING
    answer = requests.get(f"{host}/api/documents/{document}/", headers=headers, timeout=_TIMEOUT)
    answer.raise_for_status()
    return OWN_TEXT if answer.json().get("archived_file_name") else NOT_POSSIBLE


def replace_copy(
    itype: str,
    cfg: dict[str, Any],
    creds: dict[str, Any],
    *,
    old: Path,
    new: Path,
    link: str | None = None,
    ai_metadata: str | None = None,
) -> str:
    """Replace the delivered copy of *old* by *new* under the same name, in the same place.

    Args:
        itype: The ``IntegrationType`` of the destination.
        cfg: Its config with the folder already filled in for this document.
        creds: Its decrypted credentials.
        old: The file as it was delivered.
        new: The file that takes its place; its name is the delivered name.
        link: The recorded link to the copy, where there is one.
        ai_metadata: The metadata of the document, used to find its page in Notion.

    Returns:
        One of the results defined in this module.

    Raises:
        Exception: When the destination does not answer as expected. Calling it again is safe.
    """
    if itype in _BY_PATH:
        return _replace_by_path(itype, cfg, creds, old, new)
    if itype == IntegrationType.GOOGLE_DRIVE:
        return _replace_in_google_drive(cfg, creds, old, new, link)
    if itype == IntegrationType.NOTION:
        return _replace_in_notion(cfg, creds, old, new, link, ai_metadata)
    if itype == IntegrationType.PAPERLESS:
        return _look_in_paperless(cfg, creds, old)
    return NOT_POSSIBLE
