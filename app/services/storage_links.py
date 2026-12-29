"""Make a link to the copy of a document at the person's own storage, so that somebody without an account can see it.

Dropbox, Google Drive, OneDrive and Nextcloud can do that. The link points to the file there and works without
DocuElevate. It is ended there again: by hand, on its last day, or when the document is deleted here or may no longer
be shared. A link that somebody made at the storage before is shown, but never ended from here.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import FileRecord, IntegrationType, StorageLink, UserIntegration
from app.utils.copy_removal import PLACES, CopyKept, DeliveredCopy
from app.utils.protection import LEVEL_E
from app.utils.trash import with_trashed
from app.utils.trashed_copies import describe_copy, find_places, reach

logger = logging.getLogger(__name__)

_TIMEOUT = 60


class LinkRefused(Exception):
    """The storage did not make the link. ``key`` names the reason (``send.error_<key>``)."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


@dataclass(frozen=True)
class MadeLink:
    """A link at a storage. ``remote`` is what ending it needs; it is empty for a link that was there before."""

    url: str
    remote: dict[str, Any] = field(default_factory=dict)


class _Dropbox:
    def __init__(self, cfg: dict[str, Any], creds: dict[str, Any]) -> None:
        self.place = PLACES[IntegrationType.DROPBOX](cfg, creds)

    def make(self, copy: DeliveredCopy, until: datetime | None) -> MadeLink:
        import dropbox

        found = self._ask(lambda: self.place.look(copy))
        if found is None:
            raise LinkRefused("copy_missing")
        client = self.place.handler._client()  # type: ignore[attr-defined]
        try:
            return self._create(client, found["path"], until)
        except dropbox.exceptions.ApiError as exc:
            if not exc.error.is_settings_error():
                raise
            if until is None:
                raise LinkRefused("storage_forbids") from exc
        # Only paid plans can end a link by themselves. The worker ends it on its last day.
        return self._without_end(client, found["path"])

    def _without_end(self, client: Any, path: str) -> MadeLink:
        import dropbox

        try:
            return self._create(client, path, None)
        except dropbox.exceptions.ApiError as exc:
            if exc.error.is_settings_error():
                raise LinkRefused("storage_forbids") from exc
            raise

    def _create(self, client: Any, path: str, until: datetime | None) -> MadeLink:
        import dropbox

        wanted = dropbox.sharing.SharedLinkSettings(
            requested_visibility=dropbox.sharing.RequestedVisibility.public,
            expires=until.astimezone(timezone.utc).replace(tzinfo=None) if until else None,
        )
        try:
            url = self._ask(lambda: client.sharing_create_shared_link_with_settings(path, wanted)).url
        except dropbox.exceptions.ApiError as exc:
            if not exc.error.is_shared_link_already_exists():
                raise
            links = self._ask(lambda: client.sharing_list_shared_links(path=path, direct_only=True)).links
            if not links:
                raise
            return MadeLink(links[0].url)
        return MadeLink(url, {"url": url})

    @staticmethod
    def _ask(call: Any) -> Any:
        import dropbox

        try:
            return call()
        except dropbox.exceptions.AuthError as exc:
            missing = getattr(exc.error, "is_missing_scope", lambda: False)()
            raise LinkRefused("dropbox_scope" if missing else "storage_sign_in") from exc

    def end(self, remote: dict[str, Any]) -> None:
        import dropbox

        try:
            self.place.handler._client().sharing_revoke_shared_link(remote["url"])  # type: ignore[attr-defined]
        except dropbox.exceptions.ApiError as exc:
            if not exc.error.is_shared_link_not_found():
                raise


class _GoogleDrive:
    def __init__(self, cfg: dict[str, Any], creds: dict[str, Any]) -> None:
        self.place = PLACES[IntegrationType.GOOGLE_DRIVE](cfg, creds)

    def make(self, copy: DeliveredCopy, until: datetime | None) -> MadeLink:
        from googleapiclient.errors import HttpError

        try:
            return self._make(copy)
        except HttpError as exc:
            if exc.resp.status == 403:
                raise LinkRefused("storage_forbids") from exc
            raise

    def _make(self, copy: DeliveredCopy) -> MadeLink:
        found = self.place.look(copy)
        if found is None:
            raise LinkRefused("copy_missing")
        service = self.place.handler._service()  # type: ignore[attr-defined]
        about = (
            service.files()
            .get(fileId=found["id"], fields="webViewLink,permissions(id,type)", supportsAllDrives=True)
            .execute()
        )
        if any(one.get("type") == "anyone" for one in about.get("permissions", [])):
            return MadeLink(about["webViewLink"])
        # Google ends only access of named people by itself, so the worker ends this one.
        right = (
            service.permissions()
            .create(fileId=found["id"], body={"type": "anyone", "role": "reader"}, fields="id", supportsAllDrives=True)
            .execute()
        )
        return MadeLink(about["webViewLink"], {"file": found["id"], "permission": right["id"]})

    def end(self, remote: dict[str, Any]) -> None:
        from googleapiclient.errors import HttpError

        rights = self.place.handler._service().permissions()  # type: ignore[attr-defined]
        try:
            rights.delete(fileId=remote["file"], permissionId=remote["permission"], supportsAllDrives=True).execute()
        except HttpError as exc:
            if exc.resp.status != 404:
                raise


class _OneDrive:
    def __init__(self, cfg: dict[str, Any], creds: dict[str, Any]) -> None:
        self.place = PLACES[IntegrationType.ONEDRIVE](cfg, creds)

    def _address(self, item: str, rest: str) -> str:
        graph = self.place.handler.graph  # type: ignore[attr-defined]
        return f"{graph}/me/drive/items/{urllib.parse.quote(item)}/{rest}"

    def make(self, copy: DeliveredCopy, until: datetime | None) -> MadeLink:
        found = self.place.look(copy)
        if found is None:
            raise LinkRefused("copy_missing")
        headers = self.place.handler._headers()  # type: ignore[attr-defined]
        body = {"type": "view", "scope": "anonymous"}
        ending = {"expirationDateTime": until.strftime("%Y-%m-%dT%H:%M:%SZ")} if until else {}
        address = self._address(found["id"], "createLink")
        answer = requests.post(address, headers=headers, json={**body, **ending}, timeout=_TIMEOUT)
        if ending and answer.status_code in (400, 403):  # not every plan can end a link by itself
            answer = requests.post(address, headers=headers, json=body, timeout=_TIMEOUT)
        if answer.status_code == 403:
            raise LinkRefused("storage_forbids")
        answer.raise_for_status()
        right = answer.json()
        # 200 instead of 201 means that this link was there before.
        remote = {"item": found["id"], "permission": right["id"]} if answer.status_code == 201 else {}
        return MadeLink(right["link"]["webUrl"], remote)

    def end(self, remote: dict[str, Any]) -> None:
        address = self._address(remote["item"], f"permissions/{urllib.parse.quote(remote['permission'])}")
        answer = requests.delete(
            address,
            headers=self.place.handler._headers(),  # type: ignore[attr-defined]
            timeout=_TIMEOUT,
        )
        if answer.status_code != 404:
            answer.raise_for_status()


class _Nextcloud:
    def __init__(self, cfg: dict[str, Any], creds: dict[str, Any]) -> None:
        self.cfg = cfg
        self.creds = creds

    def _request(self, method: str, rest: str = "", **options: Any) -> requests.Response:
        base = re.split(r"/remote\.php/", str(self.cfg.get("url") or ""), maxsplit=1)[0].rstrip("/")
        return requests.request(
            method,
            f"{base}/ocs/v2.php/apps/files_sharing/api/v1/shares{rest}",
            params={"format": "json"},
            headers={"OCS-APIRequest": "true", "Accept": "application/json"},
            auth=(self.creds.get("username") or "", self.creds.get("password") or ""),
            verify=self.cfg.get("verify_ssl", True),
            timeout=_TIMEOUT,
            allow_redirects=False,
            **options,
        )

    def _path(self, name: str) -> str:
        from app.tasks.upload_to_user_integration import webdav_address

        path = urllib.parse.unquote(urllib.parse.urlsplit(webdav_address(self.cfg, "")).path) + name
        match = re.search(r"/remote\.php/(?:webdav|dav/files/[^/]+)(/.*)$", path)
        if match is None:
            raise LinkRefused("storage_forbids")
        return match.group(1)

    def make(self, copy: DeliveredCopy, until: datetime | None) -> MadeLink:
        body = {"path": self._path(copy.name), "shareType": 3, "permissions": 1}
        if until:
            body["expireDate"] = until.strftime("%Y-%m-%d")
        answer = self._request("POST", data=body)
        reasons = {401: "storage_sign_in", 403: "storage_forbids", 404: "copy_missing"}
        if answer.status_code in reasons:
            raise LinkRefused(reasons[answer.status_code])
        answer.raise_for_status()
        share = answer.json()["ocs"]["data"]
        return MadeLink(share["url"], {"share": str(share["id"])})

    def end(self, remote: dict[str, Any]) -> None:
        answer = self._request("DELETE", f"/{urllib.parse.quote(remote['share'])}")
        if answer.status_code != 404:
            answer.raise_for_status()


#: Storages that can show a file to somebody without an account.
LINKERS: dict[str, Any] = {
    IntegrationType.DROPBOX: _Dropbox,
    IntegrationType.GOOGLE_DRIVE: _GoogleDrive,
    IntegrationType.ONEDRIVE: _OneDrive,
    IntegrationType.NEXTCLOUD: _Nextcloud,
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def storages(db: Session, record: FileRecord) -> list[UserIntegration]:
    """Return the owner's storages that have a copy of *record* and can make a link to it."""
    return [
        row
        for row in find_places(db, [record]).removable.values()
        if row.integration_type in LINKERS and row.credentials_owner_id in (None, row.owner_id)
    ]


def open_links(db: Session, owner_id: str, file_id: int | None = None) -> list[StorageLink]:
    """Return the links of this person that have not been ended, newest first."""
    query = db.query(StorageLink).filter(StorageLink.owner_id == owner_id, StorageLink.ended_at.is_(None))
    if file_id is not None:
        query = query.filter(StorageLink.file_id == file_id)
    return query.order_by(StorageLink.id.desc()).all()


def make(
    db: Session, record: FileRecord, integration: UserIntegration, owner_id: str, *, days: int | None
) -> StorageLink | str:
    """Make a link to the copy at *integration*. Commits.

    Returns:
        The link, or only its address when somebody made it at the storage before.

    Raises:
        LinkRefused: When there is no link.
    """
    if record.protection_level == LEVEL_E:
        raise LinkRefused("protected")
    known = [one for one in open_links(db, owner_id, int(record.id)) if one.integration_id == integration.id]
    if known:
        return known[0]
    until = _now().replace(microsecond=0) + timedelta(days=days) if days else None
    copy = describe_copy(db, record, int(integration.id))
    if copy is None:
        raise LinkRefused("copy_missing")
    try:
        cfg, creds = reach(integration, record)
        made = LINKERS[str(integration.integration_type)](cfg, creds).make(copy, until)
    except LinkRefused:
        raise
    except CopyKept as exc:
        raise LinkRefused("copy_missing") from exc
    except Exception as exc:  # noqa: BLE001 - every storage fails in its own way
        logger.warning("No link for file %s at %s: %s", record.id, integration.id, type(exc).__name__)
        raise LinkRefused("storage_failed") from exc
    if urllib.parse.urlsplit(made.url).scheme not in ("https", "http"):
        raise LinkRefused("storage_failed")
    if not made.remote:
        return made.url
    link = StorageLink(
        owner_id=owner_id,
        file_id=record.id,
        integration_id=integration.id,
        label=str(integration.name)[:255],
        title=str(record.document_title or record.original_filename or "")[:300],
        url=made.url,
        remote=json.dumps(made.remote),
        expires_at=until,
        created_at=_now(),
    )
    db.add(link)
    db.commit()
    return link


def end(db: Session, link: StorageLink) -> bool:
    """End a link at its storage. Commits. ``False`` means that the storage did not do it."""
    integration = db.get(UserIntegration, link.integration_id)
    if integration is None or integration.owner_id != link.owner_id or integration.integration_type not in LINKERS:
        return False
    try:
        cfg, creds = reach(integration, None)
        LINKERS[str(integration.integration_type)](cfg, creds).end(json.loads(str(link.remote)))
    except Exception as exc:  # noqa: BLE001 - tried again by the worker, the page says so
        logger.warning("Link %s still works at its storage: %s", link.id, type(exc).__name__)
        return False
    link.ended_at = _now()  # type: ignore[assignment]
    db.commit()
    return True


def end_all_at(db: Session, integration_id: int) -> None:
    """End the links at a storage before its access is deleted here. What fails stays in the person's list."""
    for link in db.query(StorageLink).filter_by(integration_id=integration_id, ended_at=None).all():
        end(db, link)


def reachable(db: Session, link: StorageLink) -> bool:
    """Tell whether DocuElevate still has the access that ending the link needs."""
    return db.query(UserIntegration.id).filter_by(id=link.integration_id, owner_id=link.owner_id).first() is not None


def end_due(db: Session, limit: int = 200) -> dict[str, int]:
    """End every link whose last day is over or whose document is gone."""
    kept = with_trashed(db.query(FileRecord.id)).filter(FileRecord.deleted_at.is_(None))
    due = (
        db.query(StorageLink)
        .join(UserIntegration, UserIntegration.id == StorageLink.integration_id)
        .filter(
            StorageLink.ended_at.is_(None),
            or_(StorageLink.expires_at <= _now(), StorageLink.file_id.is_(None), StorageLink.file_id.notin_(kept)),
        )
        .order_by(StorageLink.id)
        .limit(limit)
        .all()
    )
    done = [end(db, link) for link in due]
    return {"ended": sum(done), "left": len(done) - sum(done)}
