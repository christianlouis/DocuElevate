"""Remove copies of junk documents from the storage destinations they were delivered to.

Companion to :mod:`app.utils.junk_cleanup`. That command removes junk documents from DocuElevate itself; this one
finds the copies that ``upload_to_user_integration`` already put into the owner's destinations (Dropbox, Google
Drive, OneDrive, Nextcloud/WebDAV, S3, SFTP, Paperless, Notion) and removes them there.

Run it *before* ``junk_cleanup --apply``: it reads the delivered file names from the document records.

* Dry run by default: lists every destination, how many junk copies it holds and how a removal can be undone.
* ``--apply`` removes the copies the reversible way and writes a JSON manifest of every removed item:

  ===============  ==========================================================  ===============================
  Destination      Removal                                                     Undo (``--restore MANIFEST``)
  ===============  ==========================================================  ===============================
  Dropbox          delete (Dropbox keeps deleted files and their revisions)    restore the recorded revision
  Google Drive     move to trash                                               untrash
  OneDrive         delete into the recycle bin                                 restore from recycle bin
  Nextcloud        move into ``<folder>/_junk-cleanup/``                       move back
  WebDAV           move into ``<folder>/_junk-cleanup/``                       move back
  SFTP             rename into ``<folder>/_junk-cleanup/``                     rename back
  S3               versioned bucket: delete (delete marker), else move into    remove delete marker / move back
                   ``<prefix>_junk-cleanup/``
  Paperless        delete into the Paperless trash                             restore from trash
  Notion           move page to trash                                          restore page
  ===============  ==========================================================  ===============================

* E-mail destinations (for example a mail-in address of a notes app) cannot be reached and are only reported.

A remote item is matched only by its exact delivered name (or, for Notion and Paperless, its exact title) and only
when no other document of the same owner carries that name, so real documents are never touched.

Run inside a DocuElevate container::

    python -m app.utils.destination_cleanup --group sophos-up2date --group mail-system --integration-id 12
    python -m app.utils.destination_cleanup ... --apply [--destination 1 --destination 4]
    python -m app.utils.destination_cleanup --restore /workdir/junk-cleanup/destinations-<ts>.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import logging
import os
import posixpath
import sys
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import requests
from defusedxml import ElementTree
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

QUARANTINE = "_junk-cleanup"
_TIMEOUT = 60
REMOVE_BATCH = 250


@dataclass
class Expected:
    """What the junk copies are called at the destinations, and which names real documents use."""

    names: set[str] = field(default_factory=set)
    titles: set[str] = field(default_factory=set)
    protected_names: set[str] = field(default_factory=set)
    protected_titles: set[str] = field(default_factory=set)

    def name_ok(self, name: str) -> bool:
        return name in self.names and name not in self.protected_names

    def title_ok(self, title: str) -> bool:
        return (title in self.titles and title not in self.protected_titles) or self.name_ok(title)


def _title_of(ai_metadata: str | None) -> str | None:
    try:
        data = json.loads(ai_metadata) if ai_metadata else {}
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("title", "filename"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    return None


def expected_names(db: Session, ids: list[int]) -> tuple[str | None, Expected]:
    """Build the delivered names/titles of the junk documents and of all other documents of the same owner."""
    from app.models import FileRecord

    junk_ids = set(ids)
    exp = Expected()
    owners: set[str | None] = set()
    for start in range(0, len(ids), 500):
        for record in db.query(FileRecord).filter(FileRecord.id.in_(ids[start : start + 500])):
            owners.add(record.owner_id)
            if record.processed_file_path:
                exp.names.add(os.path.basename(record.processed_file_path))
            title = _title_of(record.ai_metadata)
            if title:
                exp.titles.add(title)
    if len(owners) > 1:
        raise ValueError("Junk documents belong to more than one owner; limit the run with --integration-id")
    owner_id = next(iter(owners), None)
    query = db.query(FileRecord.id, FileRecord.processed_file_path, FileRecord.ai_metadata).filter(
        FileRecord.owner_id == owner_id
    )
    for file_id, path, ai_metadata in query.yield_per(1000):
        if file_id in junk_ids:
            continue
        if path:
            exp.protected_names.add(os.path.basename(path))
        title = _title_of(ai_metadata)
        if title:
            exp.protected_titles.add(title)
    return owner_id, exp


# --------------------------------------------------------------------------------------------------------------
# Destination handlers. Each returns plain dicts so the manifest can be written as JSON and replayed.
# --------------------------------------------------------------------------------------------------------------


class Handler:
    """Find, remove and restore junk copies at one destination."""

    undo = "not removable"

    def __init__(self, cfg: dict[str, Any], creds: dict[str, Any]) -> None:
        self.cfg = cfg
        self.creds = creds

    def find(self, exp: Expected) -> list[dict[str, Any]]:  # pragma: no cover - interface
        raise NotImplementedError

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:  # pragma: no cover - interface
        raise NotImplementedError

    def restore(self, items: list[dict[str, Any]]) -> int:  # pragma: no cover - interface
        raise NotImplementedError


class DropboxHandler(Handler):
    undo = "Dropbox keeps deleted files; --restore puts the recorded revision back"

    def _client(self) -> Any:
        import dropbox

        from app.utils.dropbox_credentials import resolve_dropbox_oauth_credentials

        app_key, app_secret, refresh_token = resolve_dropbox_oauth_credentials(self.creds)
        return dropbox.Dropbox(app_key=app_key, app_secret=app_secret, oauth2_refresh_token=refresh_token)

    def _folder(self) -> str:
        folder = (self.cfg.get("folder") or "/DocuElevate").rstrip("/")
        return folder if folder.startswith("/") else "/" + folder

    def find(self, exp: Expected) -> list[dict[str, Any]]:
        import dropbox

        dbx = self._client()
        items = []
        result = dbx.files_list_folder(self._folder(), limit=2000)
        while True:
            for entry in result.entries:
                if isinstance(entry, dropbox.files.FileMetadata) and exp.name_ok(entry.name):
                    items.append({"path": entry.path_display, "rev": entry.rev, "name": entry.name})
            if not result.has_more:
                return items
            result = dbx.files_list_folder_continue(result.cursor)

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        import dropbox

        dbx = self._client()
        done = []
        for start in range(0, len(items), 1000):
            chunk = items[start : start + 1000]
            launch = dbx.files_delete_batch([dropbox.files.DeleteArg(i["path"]) for i in chunk])
            status = launch
            if launch.is_async_job_id():
                job = launch.get_async_job_id()
                while True:
                    time.sleep(2)
                    status = dbx.files_delete_batch_check(job)
                    if not status.is_in_progress():
                        break
            if status.is_complete():
                for item, entry in zip(chunk, status.get_complete().entries, strict=False):
                    if entry.is_success():
                        done.append(item)
        return done

    def restore(self, items: list[dict[str, Any]]) -> int:
        dbx = self._client()
        for item in items:
            dbx.files_restore(item["path"], item["rev"])
        return len(items)


class GoogleDriveHandler(Handler):
    undo = "moved to the Google Drive trash; --restore untrashes"

    def _service(self) -> Any:
        from googleapiclient.discovery import build

        from app.config import settings

        refresh_token = self.creds.get("refresh_token") or ""
        if settings.google_drive_client_id and settings.google_drive_client_secret and refresh_token:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials

            creds = Credentials(
                None,
                refresh_token=refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=settings.google_drive_client_id,
                client_secret=settings.google_drive_client_secret,
                scopes=[self.creds.get("scope") or "https://www.googleapis.com/auth/drive.file"],
            )
            creds.refresh(Request())
        else:
            from google.oauth2.service_account import Credentials as SACredentials

            creds = SACredentials.from_service_account_info(
                json.loads(self.creds.get("credentials_json") or "{}"),
                scopes=["https://www.googleapis.com/auth/drive"],
            )
        return build("drive", "v3", credentials=creds)

    def find(self, exp: Expected) -> list[dict[str, Any]]:
        service = self._service()
        folder = self.cfg.get("folder_id") or "root"
        items, token = [], None
        while True:
            resp = (
                service.files()
                .list(
                    q=f"'{folder}' in parents and trashed=false",
                    fields="nextPageToken, files(id, name)",
                    pageSize=1000,
                    pageToken=token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            items += [{"id": f["id"], "name": f["name"]} for f in resp.get("files", []) if exp.name_ok(f["name"])]
            token = resp.get("nextPageToken")
            if not token:
                return items

    def _set_trashed(self, items: list[dict[str, Any]], trashed: bool) -> list[dict[str, Any]]:
        service = self._service()
        done = []
        for item in items:
            service.files().update(fileId=item["id"], body={"trashed": trashed}, supportsAllDrives=True).execute()
            done.append(item)
        return done

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self._set_trashed(items, True)

    def restore(self, items: list[dict[str, Any]]) -> int:
        return len(self._set_trashed(items, False))


class OneDriveHandler(Handler):
    undo = "deleted into the OneDrive recycle bin; --restore restores (OneDrive personal)"
    graph = "https://graph.microsoft.com/v1.0"

    def _headers(self) -> dict[str, str]:
        import msal

        app = msal.ConfidentialClientApplication(
            client_id=self.creds.get("client_id") or "",
            client_credential=self.creds.get("client_secret") or "",
            authority=f"https://login.microsoftonline.com/{self.cfg.get('tenant_id') or 'common'}",
        )
        scopes = ["https://graph.microsoft.com/.default"]
        if self.creds.get("refresh_token"):
            token = app.acquire_token_by_refresh_token(refresh_token=self.creds["refresh_token"], scopes=scopes)
        else:
            token = app.acquire_token_for_client(scopes=scopes)
        if "access_token" not in token:
            raise ValueError("OneDrive token acquisition failed")
        return {"Authorization": f"Bearer {token['access_token']}"}

    def find(self, exp: Expected) -> list[dict[str, Any]]:
        headers = self._headers()
        folder = (self.cfg.get("folder_path") or "").strip("/")
        path = "/".join(urllib.parse.quote(p) for p in folder.split("/")) if folder else ""
        url: str | None = (
            f"{self.graph}/me/drive/root:/{path}:/children" if path else f"{self.graph}/me/drive/root/children"
        ) + "?$select=id,name,file&$top=999"
        items = []
        while url:
            resp = requests.get(url, headers=headers, timeout=_TIMEOUT)
            resp.raise_for_status()
            body = resp.json()
            items += [
                {"id": i["id"], "name": i["name"]}
                for i in body.get("value", [])
                if "file" in i and exp.name_ok(i["name"])
            ]
            url = body.get("@odata.nextLink")
        return items

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        headers = self._headers()
        done = []
        for item in items:
            resp = requests.delete(f"{self.graph}/me/drive/items/{item['id']}", headers=headers, timeout=_TIMEOUT)
            if resp.status_code in (204, 404):
                done.append(item)
            else:
                logger.warning("OneDrive delete of %s failed: %s", item["name"], resp.status_code)
        return done

    def restore(self, items: list[dict[str, Any]]) -> int:
        headers = self._headers()
        restored = 0
        for item in items:
            resp = requests.post(
                f"{self.graph}/me/drive/items/{item['id']}/restore", headers=headers, json={}, timeout=_TIMEOUT
            )
            restored += resp.status_code in (200, 201)
        return restored


class WebDavHandler(Handler):
    undo = f"moved into <folder>/{QUARANTINE}/; --restore moves back"

    def _folder_url(self) -> str:
        url = (self.cfg.get("url") or "").rstrip("/") + "/"
        folder = (self.cfg.get("folder") or "").strip("/")
        return urllib.parse.urljoin(url, urllib.parse.quote(folder) + "/" if folder else "")

    def _auth(self) -> tuple[str, str]:
        return (self.creds.get("username") or "", self.creds.get("password") or "")

    def _verify(self) -> bool:
        return bool(self.cfg.get("verify_ssl", True))

    def find(self, exp: Expected) -> list[dict[str, Any]]:
        base = self._folder_url()
        resp = requests.request(
            "PROPFIND", base, auth=self._auth(), headers={"Depth": "1"}, verify=self._verify(), timeout=300
        )
        resp.raise_for_status()
        tree = ElementTree.fromstring(resp.content)
        items = []
        for href in tree.iter("{DAV:}href"):
            name = urllib.parse.unquote(posixpath.basename((href.text or "").rstrip("/")))
            if name and exp.name_ok(name):
                items.append({"url": urllib.parse.urljoin(base, urllib.parse.quote(name)), "name": name})
        return items

    def _quarantine_url(self) -> str:
        return urllib.parse.urljoin(self._folder_url(), QUARANTINE + "/")

    def _move(self, source: str, target: str) -> bool:
        resp = requests.request(
            "MOVE",
            source,
            auth=self._auth(),
            headers={"Destination": target, "Overwrite": "T"},
            verify=self._verify(),
            timeout=_TIMEOUT,
        )
        return resp.status_code in (201, 204)

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        quarantine = self._quarantine_url()
        requests.request("MKCOL", quarantine, auth=self._auth(), verify=self._verify(), timeout=_TIMEOUT)
        done = []
        for item in items:
            target = urllib.parse.urljoin(quarantine, urllib.parse.quote(item["name"]))
            if self._move(item["url"], target):
                done.append({**item, "moved_to": target})
        return done

    def restore(self, items: list[dict[str, Any]]) -> int:
        return sum(self._move(item["moved_to"], item["url"]) for item in items)


class SftpHandler(Handler):
    undo = f"renamed into <folder>/{QUARANTINE}/; --restore renames back"

    def _connect(self) -> tuple[Any, Any]:
        import paramiko

        from app.config import settings

        ssh = paramiko.SSHClient()
        known_hosts = getattr(settings, "sftp_known_hosts_file", None) or self.cfg.get("known_hosts_file")
        if known_hosts:
            ssh.load_host_keys(known_hosts)
        else:
            ssh.load_system_host_keys()
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        kwargs: dict[str, Any] = {
            "hostname": self.cfg.get("host") or "",
            "port": int(self.cfg.get("port") or 22),
            "username": self.cfg.get("username") or "",
            "timeout": 30,
            "banner_timeout": 30,
            "auth_timeout": 30,
        }
        if self.creds.get("private_key"):
            passphrase = self.creds.get("private_key_passphrase") or None
            for key_type in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
                try:
                    kwargs["pkey"] = key_type.from_private_key(
                        io.StringIO(self.creds["private_key"]), password=passphrase
                    )
                    break
                except (paramiko.SSHException, ValueError):
                    continue
        else:
            kwargs["password"] = self.creds.get("password") or ""
        ssh.connect(**kwargs)
        return ssh, ssh.open_sftp()

    def _folder(self) -> str:
        return (self.cfg.get("folder") or ".").rstrip("/") or "/"

    def find(self, exp: Expected) -> list[dict[str, Any]]:
        ssh, sftp = self._connect()
        try:
            folder = self._folder()
            return [{"path": posixpath.join(folder, n), "name": n} for n in sftp.listdir(folder) if exp.name_ok(n)]
        finally:
            sftp.close()
            ssh.close()

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ssh, sftp = self._connect()
        done = []
        try:
            quarantine = posixpath.join(self._folder(), QUARANTINE)
            try:
                sftp.mkdir(quarantine)
            except OSError:
                pass
            for item in items:
                target = posixpath.join(quarantine, item["name"])
                try:
                    sftp.posix_rename(item["path"], target)
                    done.append({**item, "moved_to": target})
                except OSError as exc:
                    logger.warning("SFTP move of %s failed: %s", item["name"], exc)
        finally:
            sftp.close()
            ssh.close()
        return done

    def restore(self, items: list[dict[str, Any]]) -> int:
        ssh, sftp = self._connect()
        try:
            for item in items:
                sftp.posix_rename(item["moved_to"], item["path"])
        finally:
            sftp.close()
            ssh.close()
        return len(items)


class S3Handler(Handler):
    undo = f"versioned bucket: delete marker, else moved under <prefix>{QUARANTINE}/; --restore reverses"

    def _client(self) -> Any:
        import boto3

        kwargs: dict[str, Any] = {
            "region_name": self.cfg.get("region") or "us-east-1",
            "aws_access_key_id": self.creds.get("access_key_id"),
            "aws_secret_access_key": self.creds.get("secret_access_key"),
        }
        if self.cfg.get("endpoint_url"):
            kwargs["endpoint_url"] = self.cfg["endpoint_url"]
        from botocore.config import Config

        return boto3.client("s3", config=Config(retries={"max_attempts": 10, "mode": "adaptive"}), **kwargs)

    def _prefix(self) -> str:
        prefix = self.cfg.get("folder_prefix") or ""
        return prefix.rstrip("/") + "/" if prefix else ""

    def versioning(self) -> str:
        try:
            return self._client().get_bucket_versioning(Bucket=self.cfg["bucket"]).get("Status") or "Off"
        except Exception as exc:  # noqa: BLE001
            return f"unknown ({type(exc).__name__})"

    def find(self, exp: Expected) -> list[dict[str, Any]]:
        s3 = self._client()
        prefix = self._prefix()
        items = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=self.cfg["bucket"], Prefix=prefix):
            for obj in page.get("Contents", []):
                name = obj["Key"][len(prefix) :]
                if "/" not in name and exp.name_ok(name):
                    items.append({"key": obj["Key"], "name": name})
        return items

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        s3 = self._client()
        bucket = self.cfg["bucket"]
        versioned = self.versioning() == "Enabled"
        done = []
        if versioned:
            for start in range(0, len(items), 1000):
                chunk = items[start : start + 1000]
                resp = s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": i["key"]} for i in chunk]})
                markers = {d["Key"]: d.get("DeleteMarkerVersionId") for d in resp.get("Deleted", [])}
                done += [{**i, "delete_marker": markers[i["key"]]} for i in chunk if i["key"] in markers]
            return done
        quarantine = self._prefix() + QUARANTINE + "/"
        for item in items:
            target = quarantine + item["name"]
            s3.copy_object(Bucket=bucket, Key=target, CopySource={"Bucket": bucket, "Key": item["key"]})
            s3.delete_object(Bucket=bucket, Key=item["key"])
            done.append({**item, "moved_to": target})
        return done

    def restore(self, items: list[dict[str, Any]]) -> int:
        s3 = self._client()
        bucket = self.cfg["bucket"]
        for item in items:
            if item.get("delete_marker"):
                s3.delete_object(Bucket=bucket, Key=item["key"], VersionId=item["delete_marker"])
            elif item.get("moved_to"):
                s3.copy_object(Bucket=bucket, Key=item["key"], CopySource={"Bucket": bucket, "Key": item["moved_to"]})
                s3.delete_object(Bucket=bucket, Key=item["moved_to"])
        return len(items)


class PaperlessHandler(Handler):
    undo = "deleted into the Paperless trash; --restore restores (Paperless-ngx 2.10+)"

    def _base(self) -> tuple[str, dict[str, str]]:
        return (self.cfg.get("host") or "").rstrip("/"), {"Authorization": f"Token {self.creds.get('api_token')}"}

    def has_trash(self) -> bool:
        host, headers = self._base()
        return requests.get(f"{host}/api/trash/", headers=headers, timeout=_TIMEOUT).status_code == 200

    def find(self, exp: Expected) -> list[dict[str, Any]]:
        host, headers = self._base()
        url: str | None = f"{host}/api/documents/?page_size=500&fields=id,title"
        items = []
        while url:
            resp = requests.get(url, headers=headers, timeout=_TIMEOUT)
            resp.raise_for_status()
            body = resp.json()
            for doc in body.get("results", []):
                title = doc.get("title") or ""
                if exp.name_ok(title) or exp.name_ok(title + ".pdf") or exp.title_ok(title):
                    items.append({"id": doc["id"], "name": title})
            url = body.get("next")
        return items

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self.has_trash():
            raise RuntimeError("Paperless has no trash; refusing a permanent delete")
        host, headers = self._base()
        done = []
        for item in items:
            resp = requests.delete(f"{host}/api/documents/{item['id']}/", headers=headers, timeout=_TIMEOUT)
            if resp.status_code in (204, 404):
                done.append(item)
        return done

    def restore(self, items: list[dict[str, Any]]) -> int:
        host, headers = self._base()
        ids = [item["id"] for item in items]
        for start in range(0, len(ids), 100):
            resp = requests.post(
                f"{host}/api/trash/",
                headers=headers,
                json={"action": "restore", "documents": ids[start : start + 100]},
                timeout=_TIMEOUT,
            )
            resp.raise_for_status()
        return len(ids)


class NotionHandler(Handler):
    undo = "page moved to the Notion trash; --restore restores"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        from app.tasks.upload_to_notion import NOTION_API_URL, NOTION_VERSION

        headers = {"Authorization": f"Bearer {self.creds.get('api_token')}", "Notion-Version": NOTION_VERSION}
        for attempt in range(5):
            resp = requests.request(method, f"{NOTION_API_URL}{path}", headers=headers, timeout=_TIMEOUT, **kwargs)
            if resp.status_code != 429:
                return resp
            time.sleep(float(resp.headers.get("Retry-After") or 2**attempt))
        return resp

    def find(self, exp: Expected) -> list[dict[str, Any]]:
        from app.tasks.upload_to_notion import _resolve_data_source

        source = _resolve_data_source(self.creds.get("api_token") or "", self.cfg)
        items: list[dict[str, Any]] = []
        body: dict[str, Any] = {"page_size": 100}
        while True:
            resp = self._request("POST", f"/v1/data_sources/{source}/query", json=body)
            resp.raise_for_status()
            data = resp.json()
            for page in data.get("results", []):
                for prop in (page.get("properties") or {}).values():
                    if isinstance(prop, dict) and prop.get("type") == "title":
                        title = "".join(t.get("plain_text", "") for t in prop.get("title") or [])
                        if exp.title_ok(title):
                            items.append({"id": page["id"], "name": title})
                        break
            if not data.get("has_more"):
                return items
            body["start_cursor"] = data.get("next_cursor")
            time.sleep(0.35)

    def _trash(self, items: list[dict[str, Any]], in_trash: bool) -> list[dict[str, Any]]:
        done = []
        for item in items:
            resp = self._request("PATCH", f"/v1/pages/{item['id']}", json={"in_trash": in_trash})
            if resp.status_code == 200:
                done.append(item)
            time.sleep(0.35)
        return done

    def remove(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self._trash(items, True)

    def restore(self, items: list[dict[str, Any]]) -> int:
        return len(self._trash(items, False))


HANDLERS: dict[str, Callable[[dict[str, Any], dict[str, Any]], Handler]] = {
    "DROPBOX": DropboxHandler,
    "GOOGLE_DRIVE": GoogleDriveHandler,
    "ONEDRIVE": OneDriveHandler,
    "NEXTCLOUD": WebDavHandler,
    "WEBDAV": WebDavHandler,
    "SFTP": SftpHandler,
    "S3": S3Handler,
    "PAPERLESS": PaperlessHandler,
    "NOTION": NotionHandler,
}


def _load_integration(integration: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    from app.utils.encryption import decrypt_value

    itype = str(getattr(integration.integration_type, "value", integration.integration_type)).upper()
    cfg = json.loads(integration.config) if integration.config else {}
    raw = decrypt_value(integration.credentials) if integration.credentials else None
    creds = json.loads(raw) if raw else {}
    return itype, cfg, creds


def _destinations(db: Session, owner_id: str | None, only: list[int] | None) -> list[Any]:
    from app.models import UserIntegration

    query = db.query(UserIntegration).filter(UserIntegration.owner_id == owner_id)
    rows = [
        r
        for r in query.order_by(UserIntegration.id)
        if str(getattr(r.direction, "value", r.direction)).upper() == "DESTINATION"
    ]
    return [r for r in rows if not only or r.id in only]


def run(
    db: Session,
    *,
    groups: list[str],
    integration_id: int | None = None,
    destinations: list[int] | None = None,
    apply_changes: bool = False,
    manifest_dir: str | None = None,
) -> dict[str, Any]:
    """Report (and with ``apply_changes`` remove) junk copies at the owner's destinations."""
    from app.utils.junk_attachments import JUNK_GROUPS
    from app.utils.junk_cleanup import find_candidates
    from app.utils.network import find_blocked_integration_host

    patterns = tuple(p for group in groups for p in JUNK_GROUPS[group])
    ids, _ = find_candidates(db, patterns, integration_id)
    owner_id, exp = expected_names(db, ids)
    report: dict[str, Any] = {
        "mode": "apply" if apply_changes else "dry-run",
        "documents": len(ids),
        "distinct_names": len(exp.names),
        "destinations": [],
    }
    manifest: dict[str, Any] = {"created": dt.datetime.now(dt.timezone.utc).isoformat(), "destinations": []}
    manifest_path = None
    if apply_changes:
        from app.config import settings

        target_dir = manifest_dir or os.path.join(settings.workdir, "junk-cleanup")
        os.makedirs(target_dir, exist_ok=True)
        manifest_path = os.path.join(target_dir, f"destinations-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}.json")
        report["manifest"] = manifest_path

    def save_manifest() -> None:
        # Written after every batch, so an interrupted run can still be restored.
        if manifest_path:
            tmp = manifest_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as stream:
                json.dump(manifest, stream)
            os.replace(tmp, manifest_path)

    targets = [(i.id, i.name, *_load_integration(i)) for i in _destinations(db, owner_id, destinations)]
    # Listing remote folders can take many minutes; do not hold a database transaction open meanwhile.
    db.rollback()
    for dest_id, integration_name, itype, cfg, creds in targets:
        entry: dict[str, Any] = {"id": dest_id, "name": integration_name, "type": itype}
        report["destinations"].append(entry)
        handler_cls = HANDLERS.get(itype)
        if handler_cls is None:
            entry["status"] = "not reachable from DocuElevate; remove these copies by hand"
            continue
        blocked = find_blocked_integration_host(itype, cfg)
        if blocked:
            entry["status"] = f"skipped: host {blocked} is private"
            continue
        handler = handler_cls(cfg, creds)
        entry["undo"] = handler.undo
        try:
            found = handler.find(exp)
            entry["found"] = len(found)
            entry["examples"] = [i["name"] for i in found[:3]]
            if isinstance(handler, S3Handler):
                entry["versioning"] = handler.versioning()
            if isinstance(handler, PaperlessHandler):
                entry["trash"] = handler.has_trash()
            if apply_changes and found:
                removed: list[dict[str, Any]] = []
                manifest["destinations"].append({"id": dest_id, "type": itype, "items": removed})
                for start in range(0, len(found), REMOVE_BATCH):
                    removed.extend(handler.remove(found[start : start + REMOVE_BATCH]))
                    save_manifest()
                    logger.warning("Destination %s: removed %s of %s", dest_id, len(removed), len(found))
                entry["removed"] = len(removed)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Destination %s (%s) failed", dest_id, itype)
            entry["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        logger.warning("Destination result: %s", json.dumps({k: v for k, v in entry.items() if k != "examples"}))
    return report


def restore(db: Session, manifest_path: str) -> dict[str, Any]:
    """Undo a run from its manifest."""
    from app.models import UserIntegration

    with open(manifest_path, encoding="utf-8") as stream:
        manifest = json.load(stream)
    result = {}
    for dest in manifest["destinations"]:
        integration = db.get(UserIntegration, dest["id"])
        itype, cfg, creds = _load_integration(integration)
        result[str(dest["id"])] = HANDLERS[itype](cfg, creds).restore(dest["items"])
    return {"mode": "restore", "restored": result}


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    from app.utils.junk_attachments import JUNK_GROUPS

    parser = argparse.ArgumentParser(description="Remove junk copies from storage destinations (dry run by default).")
    parser.add_argument("--group", action="append", choices=sorted(JUNK_GROUPS))
    parser.add_argument("--integration-id", type=int, help="Only documents from this source integration")
    parser.add_argument("--destination", type=int, action="append", help="Only this destination id (repeatable)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--restore", metavar="MANIFEST")
    parser.add_argument("--manifest-dir")
    args = parser.parse_args(argv)

    from app.config import settings
    from app.database import SessionLocal
    from app.utils.config_loader import reload_settings_from_db

    # Settings saved in the UI (API client ids, Meilisearch, Qdrant) live in the database, not the environment.
    reload_settings_from_db(settings)

    with SessionLocal() as db:
        if args.restore:
            result = restore(db, args.restore)
        else:
            result = run(
                db,
                groups=args.group or ["sophos-up2date"],
                integration_id=args.integration_id,
                destinations=args.destination,
                apply_changes=args.apply,
                manifest_dir=args.manifest_dir,
            )
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
