"""Dropbox, Google Drive and OneDrive accounts for tests, answering at the HTTP level of the three providers."""

import json
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import requests

_FOLDER = "application/vnd.google-apps.folder"
_PAGE = 3


def _answer(status: int, data: dict[str, Any], content: bytes | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = content if content is not None else json.dumps(data).encode()
    return response


class CloudAccounts:
    """Each account starts with ``/Archive``, ``/Post & Papers/2026`` and two PDFs. Pages hold three entries."""

    FULL = "https://www.googleapis.com/auth/drive"
    READONLY = "https://www.googleapis.com/auth/drive.readonly"
    OWN_FILES = "https://www.googleapis.com/auth/drive.file"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.revoked: set[str] = set()
        self.renewed: dict[str, str] = {}
        self.app_rejected = False
        self.down = False
        #: Whether the Google grant only covers files the app created.
        self.narrow = False
        self._own: set[str] = set()
        # Path to whether it is a folder. Google uses "gid-<n>" for the n-th entry.
        self.entries: dict[str, dict[str, bool]] = {
            name: {
                "/letter.pdf": False,
                "/Post & Papers": True,
                "/Archive": True,
                "/Post & Papers/2026": True,
                "/Post & Papers/2026/january.pdf": False,
            }
            for name in ("dropbox", "google_drive", "onedrive")
        }

    def add(self, provider: str, path: str) -> None:
        """Add a folder as if the person had made it."""
        self.entries[provider][path] = True

    def names(self, provider: str) -> list[str]:
        """Return the names of all entries."""
        return [path.rsplit("/", 1)[1] for path in self.entries[provider]]

    def _children(self, provider: str, parent: str) -> list[str]:
        return [path for path in self.entries[provider] if path.rsplit("/", 1)[0] == parent]

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """Stand in for ``requests.request``."""
        self.calls.append((method, url))
        if self.down:
            raise requests.ConnectionError("no route")
        parts = urlsplit(url)
        if "oauth2" in parts.path or parts.path == "/token":
            return self._token(parts.hostname or "", kwargs["data"])
        if not kwargs["headers"]["Authorization"].endswith("-access"):
            return _answer(401, {})
        query = {key: values[0] for key, values in parse_qs(parts.query).items()} | (kwargs.get("params") or {})
        handler = {
            "api.dropboxapi.com": self._dropbox,
            "www.googleapis.com": self._google,
            "graph.microsoft.com": self._graph,
        }[parts.hostname or ""]
        return handler(method, unquote(parts.path), query, kwargs)

    def _token(self, host: str, data: dict[str, Any]) -> requests.Response:
        provider = {
            "api.dropboxapi.com": "dropbox",
            "oauth2.googleapis.com": "google_drive",
            "login.microsoftonline.com": "onedrive",
        }[host]
        if self.app_rejected or data["client_secret"] != "operator-secret":
            return _answer(401, {"error": "invalid_client"})
        if data["grant_type"] == "authorization_code":
            self.revoked.discard(provider)
            answer = {"access_token": f"{provider}-access", "refresh_token": f"{provider}-grant"}
            return _answer(200, answer)
        if provider in self.revoked or not data["refresh_token"].startswith(f"{provider}-grant"):
            return _answer(400, {"error": "invalid_grant"})
        answer = {"access_token": f"{provider}-access"}
        if provider in self.renewed:
            answer["refresh_token"] = self.renewed[provider]
        return _answer(200, answer)

    # -- Dropbox -------------------------------------------------------------------------------------------------

    def _dropbox(self, method: str, path: str, query: dict, kwargs: dict) -> requests.Response:
        entries, body = self.entries["dropbox"], kwargs["json"]
        action = path.removeprefix("/2/files/")

        def show(item: str) -> dict[str, Any]:
            return {
                ".tag": "folder" if entries[item] else "file",
                "name": item.rsplit("/", 1)[1],
                "path_display": item,
            }

        if action == "get_metadata":
            if body["path"] not in entries:
                return _answer(409, {"error_summary": "path/not_found/."})
            return _answer(200, show(body["path"]))
        if action == "create_folder_v2":
            if body["path"] in entries:
                return _answer(409, {"error_summary": "path/conflict/folder/."})
            entries[body["path"]] = True
            return _answer(200, {"metadata": show(body["path"])})
        parent, start = (body["path"], 0) if action == "list_folder" else body["cursor"].rsplit("|", 1)
        start = int(start)
        if parent and not entries.get(parent):
            return _answer(409, {"error_summary": "path/not_found/."})
        found = self._children("dropbox", parent)
        return _answer(
            200,
            {
                "entries": [show(item) for item in found[start : start + _PAGE]],
                "has_more": start + _PAGE < len(found),
                "cursor": f"{parent}|{start + _PAGE}",
            },
        )

    # -- Google Drive --------------------------------------------------------------------------------------------

    def _google_item(self, path: str) -> dict[str, Any]:
        paths = list(self.entries["google_drive"])
        parent = path.rsplit("/", 1)[0]
        return {
            "id": f"gid-{paths.index(path)}",
            "name": path.rsplit("/", 1)[1],
            "mimeType": _FOLDER if self.entries["google_drive"][path] else "application/pdf",
            "parents": [f"gid-{paths.index(parent)}" if parent else "gid-root"],
            "ownedByMe": True,
        }

    def _google(self, method: str, path: str, query: dict, kwargs: dict) -> requests.Response:
        entries = self.entries["google_drive"]
        items = {item["id"]: (p, item) for p in entries for item in [self._google_item(p)]}
        if method == "POST":
            parent = (kwargs["json"].get("parents") or [""])[0]
            new = f"{items[parent][0] if parent else ''}/{kwargs['json']['name']}"
            entries[new] = True
            self._own.add(new)
            return _answer(200, self._google_item(new))
        file_id = path.removeprefix("/drive/v3/files").strip("/")
        if file_id == "gid-root":
            if self.narrow:
                return _answer(404, {})
            return _answer(200, {"id": file_id, "name": "My Drive", "mimeType": _FOLDER, "ownedByMe": True})
        if file_id:
            if file_id not in items or (self.narrow and items[file_id][0] not in self._own):
                return _answer(404, {})
            return _answer(200, items[file_id][1])
        text = query["q"]
        match = re.match(r"'([^']+)' in parents", text)
        if "sharedWithMe" in text:
            found = []
        elif match:
            wanted = "gid-root" if match[1] == "root" else match[1]
            found = [item for _, item in items.values() if wanted in item["parents"]]
        else:
            found = [item for p, item in items.values() if p in self._own]
        if f"mimeType = '{_FOLDER}'" in text:
            found = [item for item in found if item["mimeType"] == _FOLDER]
        start = int(query.get("pageToken") or 0)
        answer: dict[str, Any] = {"files": found[start : start + _PAGE]}
        if start + _PAGE < len(found):
            answer["nextPageToken"] = str(start + _PAGE)
        return _answer(200, answer)

    # -- OneDrive ------------------------------------------------------------------------------------------------

    def _graph(self, method: str, path: str, query: dict, kwargs: dict) -> requests.Response:
        entries = self.entries["onedrive"]
        if path.startswith("/download/"):
            return _answer(200, {}, b"%PDF")
        rest = path.removeprefix("/v1.0/me/drive/root")
        listing = rest.endswith("/children")
        folder = rest.removesuffix("/children").strip(":").rstrip("/")

        def show(item: str) -> dict[str, Any]:
            data: dict[str, Any] = {"id": f"od-{item}", "name": item.rsplit("/", 1)[1]}
            if entries[item]:
                return {**data, "folder": {"childCount": 0}}
            return {**data, "file": {}, "@microsoft.graph.downloadUrl": "https://graph.microsoft.com/download/x"}

        if folder and folder not in entries:
            return _answer(404, {})
        if not listing:
            return _answer(200, show(folder))
        if method == "POST":
            new = f"{folder}/{kwargs['json']['name']}"
            if new in entries:
                return _answer(409, {"error": {"code": "nameAlreadyExists"}})
            entries[new] = True
            return _answer(201, show(new))
        found = [show(item) for item in self._children("onedrive", folder)]
        start = int(query.get("$skiptoken") or 0)
        answer: dict[str, Any] = {"value": found[start : start + _PAGE]}
        if start + _PAGE < len(found):
            answer["@odata.nextLink"] = f"https://graph.microsoft.com{path}?$skiptoken={start + _PAGE}".replace(
                " ", "%20"
            )
        return _answer(200, answer)
