"""Browse, create and choose folders in a connected cloud account: one contract for every provider.

Everything runs on the server with the encrypted grant stored in the integration. No access token reaches the
browser, and each call renews its access itself, so neither the web app nor a worker needs a restart.

A folder is named by an opaque reference: the path in Dropbox, OneDrive and Box, the file id in Google Drive, where two
folders can share a name and a path is therefore not stable. The empty reference is the top of the account.
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests
from sqlalchemy.orm import Session

from app.config import settings
from app.models import IntegrationDirection, IntegrationType, UserIntegration
from app.utils.box_client import BoxClient, BoxError, BoxSignInError, bound_credentials
from app.utils.dropbox_credentials import resolve_dropbox_oauth_credentials
from app.utils.onedrive_credentials import OneDriveSignInError, renew_onedrive_access

logger = logging.getLogger(__name__)

_TIMEOUT = 20
_MAX_PAGES = 20
_MAX_DEPTH = 30
_FOLDER_MIME = "application/vnd.google-apps.folder"
_GOOGLE_FULL = "https://www.googleapis.com/auth/drive"
_GOOGLE_READONLY = "https://www.googleapis.com/auth/drive.readonly"
_GOOGLE_FILE = "https://www.googleapis.com/auth/drive.file"
_GRAPH = "https://graph.microsoft.com/v1.0"


class CloudFolderError(Exception):
    """A problem the person can be told about. ``code`` names the message ``folder_picker.error_<code>``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CloudFolder:
    """One folder: its opaque reference, its name and a readable path."""

    ref: str
    name: str
    path: str


def _call(method: str, url: str, **kwargs: Any) -> requests.Response:
    """Send one request to a provider. The hosts are fixed; redirects are never followed with a token."""
    try:
        response = requests.request(method, url, timeout=_TIMEOUT, allow_redirects=False, **kwargs)
    except requests.RequestException as exc:
        raise CloudFolderError("unreachable") from exc
    if response.status_code == 429 or response.status_code >= 500:
        raise CloudFolderError("unreachable")
    return response


def _body(response: requests.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _renew(url: str, client_id: str, client_secret: str, refresh_token: str) -> str:
    """Trade a stored refresh token for a short-lived access token (Dropbox and Google)."""
    response = _call(
        "POST",
        url,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    data = _body(response)
    if response.status_code == 200 and data.get("access_token"):
        return str(data["access_token"])
    raise CloudFolderError("app" if data.get("error") in ("invalid_client", "unauthorized_client") else "expired")


def _clean_path(ref: str) -> str:
    """Return ``""`` for the top or ``/a/b``. Dot segments never reach a provider."""
    parts = [part for part in ref.strip().split("/") if part]
    if any(part in (".", "..") for part in parts):
        raise CloudFolderError("not_found")
    return "".join(f"/{part}" for part in parts)


def _path_trail(path: str) -> list[CloudFolder]:
    trail: list[CloudFolder] = []
    for part in path.split("/")[1:]:
        parent = trail[-1].path if trail else ""
        trail.append(CloudFolder(f"{parent}/{part}", part, f"{parent}/{part}"))
    return trail


class FolderAccount(ABC):
    """A signed-in account of one provider."""

    #: Whether new folders may be created with the granted rights.
    can_create = True
    #: Whether the granted rights only show folders DocuElevate created itself.
    own_folders_only = False

    def __init__(self, config: dict[str, Any], credentials: dict[str, Any], is_source: bool) -> None:
        self.config = config
        self.credentials = credentials
        self.is_source = is_source

    @abstractmethod
    def sign_in(self, integration_id: int, db: Session) -> None:
        """Renew access from the stored grant or raise ``CloudFolderError``."""

    @abstractmethod
    def saved_ref(self) -> str:
        """Return the reference of the folder the integration uses now."""

    @abstractmethod
    def trail(self, ref: str) -> list[CloudFolder]:
        """Return the folders from the top down to *ref*, which must exist. The top itself is not in the list."""

    @abstractmethod
    def children(self, ref: str) -> tuple[list[CloudFolder], bool]:
        """Return the folders in *ref* and whether the list was cut."""

    @abstractmethod
    def create(self, parent: str, name: str) -> CloudFolder:
        """Create a folder. An existing folder of that name is an error, never reused."""

    @abstractmethod
    def folder_config(self, ref: str, path: str) -> dict[str, Any]:
        """Return the config keys that make the worker use this folder."""


class DropboxAccount(FolderAccount):
    """Dropbox: folders are named by their path."""

    def sign_in(self, integration_id: int, db: Session) -> None:
        """Renew access with the operator's or the person's own Dropbox app."""
        try:
            app_key, app_secret, refresh_token = resolve_dropbox_oauth_credentials(self.credentials)
        except ValueError as exc:
            raise CloudFolderError("app" if self.credentials.get("refresh_token") else "not_connected") from exc
        token = _renew("https://api.dropboxapi.com/oauth2/token", app_key, app_secret, refresh_token)
        self._headers = {"Authorization": f"Bearer {token}"}

    def _api(self, name: str, payload: dict[str, Any], conflict: str = "not_found") -> dict[str, Any]:
        response = _call("POST", f"https://api.dropboxapi.com/2/files/{name}", headers=self._headers, json=payload)
        data = _body(response)
        if response.status_code == 200:
            return data
        summary = str(data.get("error_summary") or "")
        if response.status_code == 401:
            raise CloudFolderError("denied" if summary.startswith("missing_scope") else "expired")
        if response.status_code == 409:
            if "no_write_permission" in summary or "insufficient_space" in summary:
                raise CloudFolderError("denied")
            raise CloudFolderError("name_taken" if "conflict" in summary else conflict)
        raise CloudFolderError("denied" if response.status_code == 403 else "not_found")

    def saved_ref(self) -> str:
        """Return the stored path."""
        return str(self.config.get("folder_path" if self.is_source else "folder") or "")

    def trail(self, ref: str) -> list[CloudFolder]:
        """Return the path of an existing folder in the spelling Dropbox shows."""
        path = _clean_path(ref)
        if not path:
            return []
        data = self._api("get_metadata", {"path": path})
        if data.get(".tag") != "folder":
            raise CloudFolderError("not_found")
        return _path_trail(str(data.get("path_display") or path))

    def children(self, ref: str) -> tuple[list[CloudFolder], bool]:
        """List the folders page by page; Dropbox mixes files into the pages."""
        data = self._api("list_folder", {"path": _clean_path(ref), "include_mounted_folders": True, "limit": 2000})
        found: list[CloudFolder] = []
        for page in range(_MAX_PAGES):
            for entry in data.get("entries", []):
                if entry.get(".tag") == "folder":
                    path = str(entry.get("path_display") or entry.get("path_lower"))
                    found.append(CloudFolder(path, str(entry["name"]), path))
            if not data.get("has_more"):
                return found, False
            if page < _MAX_PAGES - 1:
                data = self._api("list_folder/continue", {"cursor": data["cursor"]})
        return found, True

    def create(self, parent: str, name: str) -> CloudFolder:
        """Create a folder without renaming it on a conflict."""
        path = f"{_clean_path(parent)}/{name}"
        meta = self._api("create_folder_v2", {"path": path, "autorename": False}).get("metadata") or {}
        shown = str(meta.get("path_display") or path)
        return CloudFolder(shown, str(meta.get("name") or name), shown)

    def folder_config(self, ref: str, path: str) -> dict[str, Any]:
        """Sources read ``folder_path``, destinations write to ``folder``."""
        return {"folder_path" if self.is_source else "folder": path or "/"}


class GoogleDriveAccount(FolderAccount):
    """Google Drive: folders are named by their id, because names are not unique there."""

    def sign_in(self, integration_id: int, db: Session) -> None:
        """Renew access with the operator's Google app and note what the grant allows."""
        refresh_token = str(self.credentials.get("refresh_token") or "")
        if not refresh_token:
            raise CloudFolderError("not_connected")
        if not settings.google_drive_client_id or not settings.google_drive_client_secret:
            raise CloudFolderError("app")
        token = _renew(
            "https://oauth2.googleapis.com/token",
            settings.google_drive_client_id,
            settings.google_drive_client_secret,
            refresh_token,
        )
        self._headers = {"Authorization": f"Bearer {token}"}
        default = _GOOGLE_READONLY if self.is_source else _GOOGLE_FILE
        scopes = str(self.credentials.get("scope") or default).split()
        self.can_create = _GOOGLE_FULL in scopes or _GOOGLE_FILE in scopes
        self.own_folders_only = _GOOGLE_FULL not in scopes and _GOOGLE_READONLY not in scopes

    def _api(self, method: str, path: str = "", **kwargs: Any) -> dict[str, Any]:
        response = _call(method, f"https://www.googleapis.com/drive/v3/files{path}", headers=self._headers, **kwargs)
        if response.status_code == 200:
            return _body(response)
        if response.status_code == 401:
            raise CloudFolderError("expired")
        raise CloudFolderError("denied" if response.status_code == 403 else "not_found")

    @staticmethod
    def _id(ref: str) -> str:
        ref = ref.strip()
        if ref in ("", "root"):
            return ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{5,200}", ref):
            raise CloudFolderError("not_found")
        return ref

    def _search(self, query: str) -> tuple[list[dict[str, Any]], bool]:
        params = {
            "q": f"{query} and mimeType = '{_FOLDER_MIME}' and trashed = false",
            "fields": "nextPageToken, files(id, name, parents)",
            "pageSize": "1000",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        found: list[dict[str, Any]] = []
        for _ in range(_MAX_PAGES):
            data = self._api("GET", params=params)
            found += data.get("files", [])
            if not data.get("nextPageToken"):
                return found, False
            params["pageToken"] = data["nextPageToken"]
        return found, True

    def saved_ref(self) -> str:
        """Return the stored folder id."""
        return str(self.config.get("folder_id") or "")

    def trail(self, ref: str) -> list[CloudFolder]:
        """Follow the parents up to the top, or to where the granted rights end."""
        folder_id, names = self._id(ref), []
        for _ in range(_MAX_DEPTH):
            if not folder_id:
                break
            try:
                item = self._api(
                    "GET",
                    f"/{folder_id}",
                    params={"fields": "id,name,mimeType,trashed,parents,ownedByMe", "supportsAllDrives": "true"},
                )
            except CloudFolderError as exc:
                if names and exc.code in ("not_found", "denied"):
                    break  # The narrow scope does not show folders above our own.
                raise
            if item.get("trashed") or item.get("mimeType") != _FOLDER_MIME:
                raise CloudFolderError("not_found")
            parents = item.get("parents") or []
            if not parents and item.get("ownedByMe"):
                break  # "My Drive" itself
            names.append((str(item["id"]), str(item["name"])))
            folder_id = parents[0] if parents else ""
        trail: list[CloudFolder] = []
        for item_id, name in reversed(names):
            trail.append(CloudFolder(item_id, name, f"{trail[-1].path if trail else ''}/{name}"))
        return trail

    def children(self, ref: str) -> tuple[list[CloudFolder], bool]:
        """List folders. At the top, folders others shared with the person are listed too."""
        folder_id = self._id(ref)
        if folder_id:
            items, cut = self._search(f"'{folder_id}' in parents")
        elif self.own_folders_only:
            # Only our own folders are visible, wherever they are: show those whose parent we cannot see.
            items, cut = self._search("'me' in owners")
            visible = {item["id"] for item in items}
            items = [item for item in items if not visible.intersection(item.get("parents") or [])]
        else:
            items, cut = self._search("'root' in parents")
            shared, more = self._search("sharedWithMe = true")
            known = {item["id"] for item in items}
            items += [item for item in shared if item["id"] not in known]
            cut = cut or more
        return [CloudFolder(str(i["id"]), str(i["name"]), str(i["name"])) for i in items], cut

    def create(self, parent: str, name: str) -> CloudFolder:
        """Create a folder. Google would allow a second one of the same name, which nobody could tell apart."""
        siblings, _ = self.children(parent)
        if any(folder.name.casefold() == name.casefold() for folder in siblings):
            raise CloudFolderError("name_taken")
        body: dict[str, Any] = {"name": name, "mimeType": _FOLDER_MIME}
        if self._id(parent):
            body["parents"] = [self._id(parent)]
        item = self._api("POST", params={"fields": "id,name", "supportsAllDrives": "true"}, json=body)
        return CloudFolder(str(item["id"]), str(item.get("name") or name), str(item.get("name") or name))

    def folder_config(self, ref: str, path: str) -> dict[str, Any]:
        """Keep the id for the worker and the readable path for people."""
        folder_id = self._id(ref) or ("root" if self.is_source else "")
        return {"folder_id": folder_id, "folder_path": path or "/"}


class OneDriveAccount(FolderAccount):
    """OneDrive: folders are named by their path."""

    def sign_in(self, integration_id: int, db: Session) -> None:
        """Renew access and keep the refresh token Microsoft hands out with it."""
        if not self.credentials.get("refresh_token"):
            raise CloudFolderError("not_connected")
        try:
            token = renew_onedrive_access(
                self.config, self.credentials, integration_id=integration_id, db=db, timeout=_TIMEOUT
            )
        except OneDriveSignInError as exc:
            raise CloudFolderError("expired" if exc.expired else "app") from exc
        except requests.RequestException as exc:
            raise CloudFolderError("unreachable") from exc
        self._headers = {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _item(path: str, suffix: str = "") -> str:
        if not path:
            return f"{_GRAPH}/me/drive/root{suffix}"
        encoded = "/".join(quote(part, safe="") for part in path.strip("/").split("/"))
        return f"{_GRAPH}/me/drive/root:/{encoded}{':' + suffix if suffix else ''}"

    def _api(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        response = _call(method, url, headers=self._headers, **kwargs)
        if response.status_code in (200, 201):
            return _body(response)
        if response.status_code == 401:
            raise CloudFolderError("expired")
        if response.status_code == 409:
            raise CloudFolderError("name_taken")
        raise CloudFolderError("denied" if response.status_code == 403 else "not_found")

    def saved_ref(self) -> str:
        """Return the stored path."""
        return str(self.config.get("folder_path") or "")

    def trail(self, ref: str) -> list[CloudFolder]:
        """Return the path of an existing folder."""
        path = _clean_path(ref)
        if not path:
            return []
        if self._api("GET", self._item(path), params={"$select": "name,folder"}).get("folder") is None:
            raise CloudFolderError("not_found")
        return _path_trail(path)

    def children(self, ref: str) -> tuple[list[CloudFolder], bool]:
        """List the folders page by page."""
        path = _clean_path(ref)
        params: dict[str, str] | None = {"$filter": "folder ne null", "$select": "name,folder", "$top": "200"}
        url, found = self._item(path, "/children"), []
        for _ in range(_MAX_PAGES):
            data = self._api("GET", url, params=params)
            for item in data.get("value", []):
                if item.get("folder") is not None:
                    child = f"{path}/{item['name']}"
                    found.append(CloudFolder(child, str(item["name"]), child))
            url, params = str(data.get("@odata.nextLink") or ""), None
            if not url:
                return found, False
            if not url.startswith("https://graph.microsoft.com/"):
                raise CloudFolderError("unreachable")
        return found, True

    def create(self, parent: str, name: str) -> CloudFolder:
        """Create a folder; a conflict is reported."""
        if re.search(r'["*:<>?|]', name) or name.endswith("."):
            raise CloudFolderError("invalid_name")
        path = _clean_path(parent)
        item = self._api(
            "POST",
            self._item(path, "/children"),
            json={"name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"},
        )
        shown = f"{path}/{item.get('name') or name}"
        return CloudFolder(shown, str(item.get("name") or name), shown)

    def folder_config(self, ref: str, path: str) -> dict[str, Any]:
        """Sources and destinations both use ``folder_path``."""
        return {"folder_path": path or "/"}


class BoxAccount(FolderAccount):
    """Box: folders are named by their path, because the upload creates a missing folder by its path."""

    def sign_in(self, integration_id: int, db: Session) -> None:
        """Take the access of this integration's own grant."""
        with self._errors():
            self._client = BoxClient(bound_credentials(IntegrationType.BOX, integration_id, None), db)

    @staticmethod
    @contextmanager
    def _errors() -> Iterator[None]:
        """Turn the errors of the client into the ones people are told about."""
        try:
            yield
        except BoxSignInError as exc:
            raise CloudFolderError("expired" if exc.expired else "app") from exc
        except requests.RequestException as exc:
            raise CloudFolderError("unreachable") from exc
        except BoxError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status == 429 or status >= 500:
                raise CloudFolderError("unreachable") from exc
            known = {400: "invalid_name", 401: "expired", 404: "not_found"}
            raise CloudFolderError(known.get(status, "denied")) from exc

    def _find(self, ref: str) -> tuple[str, list[CloudFolder]]:
        """Return Box's id of the folder and the way down to it."""
        with self._errors():
            found = self._client.find(_clean_path(ref))
        if found is None:
            raise CloudFolderError("not_found")
        return found[-1][0] if found else "0", _path_trail("".join(f"/{name}" for _, name in found))

    def saved_ref(self) -> str:
        """Return the stored path."""
        return str(self.config.get("folder_path") or "")

    def trail(self, ref: str) -> list[CloudFolder]:
        """Return the path of an existing folder in the spelling Box shows."""
        return self._find(ref)[1]

    def children(self, ref: str) -> tuple[list[CloudFolder], bool]:
        """List the folders in *ref*."""
        folder_id, trail = self._find(ref)
        path = trail[-1].path if trail else ""
        with self._errors():
            found, cut = self._client.folders(folder_id)
        return [CloudFolder(f"{path}/{name}", name, f"{path}/{name}") for _, name in found], cut

    def create(self, parent: str, name: str) -> CloudFolder:
        """Create a folder; a conflict is reported."""
        folder_id, trail = self._find(parent)
        with self._errors():
            created, _ = self._client.create_folder(folder_id, name)
        if not created:
            raise CloudFolderError("name_taken")
        path = f"{trail[-1].path if trail else ''}/{name}"
        return CloudFolder(path, name, path)

    def folder_config(self, ref: str, path: str) -> dict[str, Any]:
        """Keep the path the upload uses."""
        return {"folder_path": path or "/"}


_ACCOUNTS: dict[str, type[FolderAccount]] = {
    "dropbox": DropboxAccount,
    "google_drive": GoogleDriveAccount,
    "onedrive": OneDriveAccount,
    "box": BoxAccount,
}
_DESTINATIONS = {
    IntegrationType.DROPBOX: "dropbox",
    IntegrationType.GOOGLE_DRIVE: "google_drive",
    IntegrationType.ONEDRIVE: "onedrive",
    IntegrationType.BOX: "box",
}
#: The page that starts the sign-in, per provider.
SIGN_IN_PAGES = {
    "dropbox": "/dropbox-setup",
    "google_drive": "/google-drive-setup",
    "onedrive": "/onedrive-setup",
    "box": "/box-setup",
}


def folder_provider(integration: UserIntegration, config: dict[str, Any]) -> str | None:
    """Return ``dropbox``, ``google_drive``, ``onedrive`` or ``box`` when folders of this integration can be browsed."""
    if integration.integration_type == IntegrationType.WATCH_FOLDER:
        source = str(config.get("source_type") or "").lower()
        # Box can be a destination, but not yet a source.
        return source if source in _ACCOUNTS and source != "box" else None
    return _DESTINATIONS.get(integration.integration_type)


def open_account(
    db: Session, integration: UserIntegration, config: dict[str, Any], credentials: dict[str, Any]
) -> FolderAccount:
    """Sign in to the account of *integration* with its stored grant."""
    provider = folder_provider(integration, config)
    if provider is None:
        raise CloudFolderError("unsupported")
    if not credentials:
        raise CloudFolderError("not_connected")
    account = _ACCOUNTS[provider](config, credentials, integration.direction == IntegrationDirection.SOURCE)
    account.sign_in(integration.id, db)
    return account


def browse(account: FolderAccount, ref: str | None) -> dict[str, Any]:
    """Return one folder with its way down from the top and the folders in it.

    Without *ref* the saved folder is opened. When that is a pattern or no longer exists, the top is opened.
    """
    if ref is None:
        saved = account.saved_ref()
        try:
            trail = [] if "{" in saved else account.trail(saved)
        except CloudFolderError as exc:
            if exc.code not in ("not_found", "denied"):
                raise
            trail = []
    else:
        trail = account.trail(ref)
    folders, truncated = account.children(trail[-1].ref if trail else "")
    return {
        "ref": trail[-1].ref if trail else "",
        "path": trail[-1].path if trail else "/",
        "trail": [{"ref": folder.ref, "name": folder.name} for folder in trail],
        "folders": [
            {"ref": folder.ref, "name": folder.name} for folder in sorted(folders, key=lambda f: f.name.casefold())
        ],
        "truncated": truncated,
        "can_create": account.can_create,
        "own_folders_only": account.own_folders_only,
    }


def create_folder(account: FolderAccount, parent: str, name: str) -> CloudFolder:
    """Create a folder called *name* in *parent*."""
    if not account.can_create:
        raise CloudFolderError("read_only")
    name = name.strip()
    if not name or len(name) > 255 or name in (".", "..") or re.search(r"[/\\\x00-\x1f\x7f]", name):
        raise CloudFolderError("invalid_name")
    return account.create(parent, name)


def chosen_config(account: FolderAccount, ref: str) -> dict[str, Any]:
    """Return the integration's config with the folder *ref*, after checking that the folder exists."""
    trail = account.trail(ref)
    current = trail[-1] if trail else CloudFolder("", "", "")
    return {**account.config, **account.folder_config(current.ref, current.path)}
