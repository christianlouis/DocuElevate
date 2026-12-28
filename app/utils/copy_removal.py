"""Take one delivered copy away from a storage destination, and bring it back.

Used when a person deletes a document in DocuElevate *and* at the storages it was filed to. Every step can be undone:

* Dropbox, Google Drive, OneDrive, Notion, Paperless and S3 buckets with versioning keep what is deleted for a while,
  so the copy is deleted there the normal way and restored from there.
* WebDAV, Nextcloud, SFTP and S3 without versioning may not keep anything. There a file is deleted only when it is,
  byte for byte, the file DocuElevate still has. Bringing it back means filing it again.

A copy is looked up by its recorded link or by its exact path, never by a similar name.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from app.models import IntegrationType
from app.utils import destination_cleanup as cleanup

_TIMEOUT = 60
_BLOCK = 1024 * 1024

#: The file at the destination is not the one DocuElevate has, and the destination has no trash.
KEPT_CHANGED = "changed"
#: Several files or pages could be meant.
KEPT_UNCLEAR = "unclear"
#: Another document uses the same copy.
KEPT_SHARED = "shared"
#: The destination has no trash, so the copy could not be brought back.
KEPT_NO_TRASH = "no_trash"
#: The address of the destination is not allowed.
KEPT_BLOCKED = "blocked"


class CopyKept(Exception):
    """The copy stays where it is; ``reason`` is one of the ``KEPT_…`` values."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class DeliveredCopy:
    """What is known about the copy of one document at one destination.

    Attributes:
        name: The file name it was delivered under.
        local: The file DocuElevate still has, if it does.
        link: The recorded link to the copy, where there is one.
        ai_metadata: The metadata of the document; its title is the title of the page in Notion.
        companion: Name of the companion file for assistants next to it, when one was written.
    """

    name: str
    local: Path | None = None
    link: str | None = None
    ai_metadata: str | None = None
    companion: str | None = None


def _same_content(local: Path | None, blocks: Iterable[bytes]) -> bool:
    if local is None or not local.is_file():
        return False
    theirs, ours = hashlib.sha256(), hashlib.sha256()
    for block in blocks:
        theirs.update(block)
    with open(local, "rb") as stream:
        for block in iter(lambda: stream.read(_BLOCK), b""):
            ours.update(block)
    return theirs.digest() == ours.digest()


class Place:
    """One destination. ``look`` finds the copy, ``take`` deletes what was found, ``put`` brings it back."""

    def __init__(self, cfg: dict[str, Any], creds: dict[str, Any]) -> None:
        self.cfg = cfg
        self.creds = creds

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        """Return what ``take`` and ``put`` need, or ``None`` when there is no copy.

        Raises:
            CopyKept: When the copy must not be deleted.
        """
        raise NotImplementedError

    def take(self, item: dict[str, Any]) -> dict[str, Any]:
        """Delete the copy and return what ``put`` needs. Raises when the destination did not do it."""
        raise NotImplementedError

    def put(self, item: dict[str, Any]) -> bool:
        """Bring the copy back. ``False`` means that it has to be filed again."""
        return False

    def drop_companion(self, copy: DeliveredCopy) -> None:
        """Delete the companion file. DocuElevate writes it again when the document comes back."""


class _HandlerPlace(Place):
    """A destination whose deleting and restoring :mod:`app.utils.destination_cleanup` already knows."""

    handler_class: type[cleanup.Handler]

    @property
    def handler(self) -> Any:
        return self.handler_class(self.cfg, self.creds)

    def take(self, item: dict[str, Any]) -> dict[str, Any]:
        done = self.handler.remove([item])
        if not done:
            raise RuntimeError("The destination did not delete the copy")
        return done[0]

    def put(self, item: dict[str, Any]) -> bool:
        return self.handler.restore([item]) == 1


class _Dropbox(_HandlerPlace):
    handler_class = cleanup.DropboxHandler

    def _path(self, copy: DeliveredCopy) -> str:
        parts = urllib.parse.urlsplit(copy.link or "")
        name = urllib.parse.parse_qs(parts.query).get("preview", [""])[0]
        if parts.path.startswith("/home") and name:  # the link names the folder of that time
            return f"{urllib.parse.unquote(parts.path.removeprefix('/home')).rstrip('/')}/{name}"
        return f"{self.handler._folder()}/{copy.name}"

    def _find(self, path: str) -> dict[str, Any] | None:
        import dropbox

        try:
            found = self.handler._client().files_get_metadata(path)
        except dropbox.exceptions.ApiError as exc:
            if exc.error.is_path() and exc.error.get_path().is_not_found():
                return None
            raise
        if not isinstance(found, dropbox.files.FileMetadata):
            return None
        return {"path": found.path_display, "rev": found.rev, "name": found.name}

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        return self._find(self._path(copy))

    def drop_companion(self, copy: DeliveredCopy) -> None:
        found = self._find(posixpath.join(posixpath.dirname(self._path(copy)), copy.companion or ""))
        if found:
            self.take(found)


class _GoogleDrive(_HandlerPlace):
    handler_class = cleanup.GoogleDriveHandler

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        from googleapiclient.errors import HttpError

        files = self.handler._service().files()
        match = re.search(r"/d/([\w-]+)", copy.link or "")
        if match:
            try:
                found = files.get(fileId=match.group(1), fields="id,name,trashed", supportsAllDrives=True).execute()
            except HttpError as exc:
                if exc.resp.status == 404:
                    return None
                raise
            return None if found.get("trashed") else {"id": found["id"], "name": found.get("name")}
        name = copy.name.replace("\\", "\\\\").replace("'", "\\'")
        answer = files.list(
            q=f"name = '{name}' and '{self.cfg.get('folder_id') or 'root'}' in parents and trashed = false",
            fields="files(id,name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        items = answer.get("files", [])
        if len(items) > 1:  # Google Drive allows the same name twice
            raise CopyKept(KEPT_UNCLEAR)
        return {"id": items[0]["id"], "name": items[0]["name"]} if items else None


class _OneDrive(_HandlerPlace):
    handler_class = cleanup.OneDriveHandler

    def _find(self, name: str) -> dict[str, Any] | None:
        handler = self.handler
        folder = (self.cfg.get("folder_path") or "").strip("/")
        path = "/".join(urllib.parse.quote(part) for part in [*folder.split("/"), name] if part)
        response = requests.get(
            f"{handler.graph}/me/drive/root:/{path}?$select=id,name", headers=handler._headers(), timeout=_TIMEOUT
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        body = response.json()
        return {"id": body["id"], "name": body.get("name")}

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        return self._find(copy.name)

    def drop_companion(self, copy: DeliveredCopy) -> None:
        found = self._find(copy.companion or "")
        if found:
            self.take(found)


class _Notion(_HandlerPlace):
    handler_class = cleanup.NotionHandler

    def _is_ours(self, handler: Any, page: str, name: str) -> bool:
        """Titles repeat. Every page DocuElevate makes names the file in its first line."""
        answer = handler._request("GET", f"/v1/blocks/{page}/children?page_size=100")
        if answer.status_code == 404:
            return False
        answer.raise_for_status()
        for block in answer.json().get("results", []):
            texts = (block.get("paragraph") or {}).get("rich_text") or []
            if "".join(text.get("plain_text") or "" for text in texts) == f"DocuElevate file: {name}":
                return True
        return False

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        from app.utils.delivered_copies import _notion_pages

        handler = self.handler
        match = re.search(r"([0-9a-f]{32})(?:[?#]|$)", copy.link or "")
        if match:
            answer = handler._request("GET", f"/v1/pages/{match.group(1)}")
            if answer.status_code == 404:
                return None
            answer.raise_for_status()
            page = answer.json()
            return None if page.get("in_trash") else {"id": page["id"], "name": copy.name}
        pages = [
            page
            for page in _notion_pages(handler, self.cfg, self.creds, copy.name, copy.ai_metadata)
            if self._is_ours(handler, page, copy.name)
        ]
        if len(pages) > 1:
            raise CopyKept(KEPT_UNCLEAR)
        return {"id": pages[0], "name": copy.name} if pages else None


class _Paperless(_HandlerPlace):
    handler_class = cleanup.PaperlessHandler

    def __init__(self, cfg: dict[str, Any], creds: dict[str, Any]) -> None:
        super().__init__({**cfg, "host": cfg.get("host") or cfg.get("url")}, creds)

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        from app.tasks.upload_to_paperless import file_checksums, find_document_by_checksum

        handler = self.handler
        host, headers = handler._base()
        match = re.match(rf"{re.escape(host)}/documents/(\d+)(?:/|$)", copy.link or "")
        number: int | None = int(match.group(1)) if match else None
        if number is None and copy.local is not None and copy.local.is_file():
            sums = file_checksums(str(copy.local))
            number = next((n for one in sums if (n := find_document_by_checksum(host, headers, one)) is not None), None)
        if number is None:
            return None
        answer = requests.get(f"{host}/api/documents/{number}/", headers=headers, timeout=_TIMEOUT)
        if answer.status_code == 404:
            return None
        answer.raise_for_status()
        if not handler.has_trash():
            raise CopyKept(KEPT_NO_TRASH)
        return {"id": number, "name": copy.name}


class _S3(_HandlerPlace):
    handler_class = cleanup.S3Handler

    def _find(self, key: str) -> dict[str, Any] | None:
        from botocore.exceptions import ClientError

        try:
            self.handler._client().head_object(Bucket=self.cfg["bucket"], Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        return {"key": key, "name": posixpath.basename(key), "versioned": self.handler.versioning() == "Enabled"}

    def _key(self, copy: DeliveredCopy) -> str:
        linked = urllib.parse.parse_qs(urllib.parse.urlsplit(copy.link or "").query).get("prefix", [""])[0]
        return linked or self.handler._prefix() + copy.name

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        found = self._find(self._key(copy))
        if found and not found["versioned"]:
            body = self.handler._client().get_object(Bucket=self.cfg["bucket"], Key=found["key"])["Body"]
            if not _same_content(copy.local, body.iter_chunks(_BLOCK)):
                raise CopyKept(KEPT_CHANGED)
        return found

    def take(self, item: dict[str, Any]) -> dict[str, Any]:
        if item["versioned"]:
            return super().take(item)
        self.handler._client().delete_object(Bucket=self.cfg["bucket"], Key=item["key"])
        return item

    def put(self, item: dict[str, Any]) -> bool:
        return bool(item.get("delete_marker")) and super().put(item)

    def drop_companion(self, copy: DeliveredCopy) -> None:
        found = self._find(posixpath.join(posixpath.dirname(self._key(copy)), copy.companion or ""))
        if found:
            self.take(found)


class _WebDav(Place):
    def _request(self, method: str, name: str, **kwargs: Any) -> requests.Response:
        from app.tasks.upload_to_user_integration import webdav_address

        return requests.request(
            method,
            webdav_address(self.cfg, name),
            auth=(self.creds.get("username") or "", self.creds.get("password") or ""),
            verify=self.cfg.get("verify_ssl", True),
            timeout=_TIMEOUT,
            allow_redirects=False,
            **kwargs,
        )

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        with self._request("GET", copy.name, stream=True) as response:
            if response.status_code == 404:
                return None
            response.raise_for_status()
            if response.status_code != 200:
                raise RuntimeError(f"WebDAV answered {response.status_code}")
            if not _same_content(copy.local, response.iter_content(_BLOCK)):
                raise CopyKept(KEPT_CHANGED)
        return {"name": copy.name}

    def _delete(self, name: str) -> None:
        response = self._request("DELETE", name)
        if response.status_code not in (200, 204, 404):
            raise RuntimeError(f"WebDAV delete failed: {response.status_code}")

    def take(self, item: dict[str, Any]) -> dict[str, Any]:
        self._delete(item["name"])
        return item

    def drop_companion(self, copy: DeliveredCopy) -> None:
        self._delete(copy.companion or "")


class _Sftp(Place):
    def _path(self, name: str) -> str:
        folder = self.cfg.get("folder") or ""
        return f"{folder.rstrip('/')}/{name}" if folder else name

    def look(self, copy: DeliveredCopy) -> dict[str, Any] | None:
        from app.utils.sftp_client import connect_sftp

        ssh = connect_sftp(self.cfg, self.creds)
        try:
            with ssh.open_sftp().open(self._path(copy.name), "rb") as stream:
                stream.prefetch()
                if not _same_content(copy.local, iter(lambda: stream.read(_BLOCK), b"")):
                    raise CopyKept(KEPT_CHANGED)
        except FileNotFoundError:
            return None
        finally:
            ssh.close()
        return {"name": copy.name}

    def _delete(self, name: str) -> None:
        from app.utils.sftp_client import connect_sftp

        ssh = connect_sftp(self.cfg, self.creds)
        try:
            ssh.open_sftp().remove(self._path(name))
        except FileNotFoundError:
            pass
        finally:
            ssh.close()

    def take(self, item: dict[str, Any]) -> dict[str, Any]:
        self._delete(item["name"])
        return item

    def drop_companion(self, copy: DeliveredCopy) -> None:
        self._delete(copy.companion or "")


#: Destinations a copy can be deleted from. Mail, webhooks, FTP, iCloud, Rclone, SharePoint, Box and Azure are missing.
PLACES: dict[str, type[Place]] = {
    IntegrationType.DROPBOX: _Dropbox,
    IntegrationType.GOOGLE_DRIVE: _GoogleDrive,
    IntegrationType.ONEDRIVE: _OneDrive,
    IntegrationType.NOTION: _Notion,
    IntegrationType.PAPERLESS: _Paperless,
    IntegrationType.S3: _S3,
    IntegrationType.WEBDAV: _WebDav,
    IntegrationType.NEXTCLOUD: _WebDav,
    IntegrationType.SFTP: _Sftp,
}
