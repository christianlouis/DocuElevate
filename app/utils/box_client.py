"""Talk to a person's Box account: keep the sign-in alive, find folders and upload files.

Box replaces the refresh token with every renewal and accepts each one only once. The grant therefore lives in one
place, the ``credentials`` of the integration's own row, and is renewed there under a row lock. Callers never pass a
token around; they name the row with :func:`bound_credentials`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from sqlalchemy.orm import Session

from app.config import settings
from app.models import IntegrationType, UserIntegration

logger = logging.getLogger(__name__)

TOKEN_URL = "https://api.box.com/oauth2/token"  # noqa: S105  # nosec B105 - an address, not a secret
_API = "https://api.box.com/2.0"
_UPLOAD = "https://upload.box.com/api/2.0"
_TIMEOUT = 30
_UPLOAD_TIMEOUT = 300
_MAX_PAGES = 20
_COMMIT_TRIES = 30
#: Box takes files in parts from 20 MB on. Larger ones are sent that way so that a worker never holds them in memory.
CHUNKED_FROM = 25 * 1024 * 1024
#: Seconds an access token must still be valid to be used for another request.
_SPARE_SECONDS = 300
#: A refresh token ends after 60 days without use. Sign-ins idle for longer than this are renewed by a daily task.
RENEW_IDLE_AFTER = timedelta(days=30)
_ROW_KEY = "integration_id"


class BoxError(RuntimeError):
    """Box refused a request. ``code`` is Box's own name for the reason, ``response`` its answer if it matters."""

    def __init__(self, message: str, *, code: str = "", response: requests.Response | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.response = response


class BoxSignInError(ValueError):
    """The stored sign-in cannot be used. ``expired`` says whether signing in again helps."""

    def __init__(self, message: str, *, expired: bool = True) -> None:
        super().__init__(message)
        self.expired = expired


def box_configured() -> bool:
    """Return whether the operator registered an app at Box, without which nobody can sign in."""
    return bool(settings.box_client_id and settings.box_client_secret)


def bound_credentials(integration_type: Any, integration_id: Any, credentials: dict[str, Any] | None) -> dict[str, Any]:
    """Return *credentials* for an upload handler; for Box with the row that holds the grant.

    The id always comes from the row that was loaded, never from the stored JSON, which its owner can write.
    """
    creds = dict(credentials or {})
    if integration_type == IntegrationType.BOX:
        creds[_ROW_KEY] = int(integration_id)
    return creds


# ---------------------------------------------------------------------------
# Sign-in
# ---------------------------------------------------------------------------


def grant_from_answer(answer: dict[str, Any]) -> dict[str, Any]:
    """Return what is stored of Box's answer to a sign-in or renewal."""
    seconds = int(answer.get("expires_in") or 3600)
    return {
        "refresh_token": str(answer["refresh_token"]),
        "access_token": str(answer["access_token"]),
        "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(),
    }


def _expires_at(grant: dict[str, Any]) -> datetime:
    try:
        moment = datetime.fromisoformat(str(grant.get("expires_at")))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _load_locked(session: Session, integration_id: int) -> tuple[UserIntegration, dict[str, Any]]:
    """Read the current grant and lock its row, so that nobody else uses the same refresh token (PostgreSQL)."""
    from app.utils.encryption import decrypt_value

    row = (
        session.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.integration_type == IntegrationType.BOX)
        .populate_existing()
        .with_for_update()
        .first()
    )
    grant = json.loads(decrypt_value(str(row.credentials)) or "{}") if row is not None and row.credentials else {}
    if row is None or not grant.get("refresh_token"):
        raise BoxSignInError("Authentication failed: Box is not connected")
    return row, grant


def _ask_for_tokens(refresh_token: str) -> dict[str, Any] | None:
    """Trade *refresh_token* for new tokens, or return None when Box no longer accepts it."""
    if not box_configured():
        raise BoxSignInError("Authentication failed: the Box app of this installation is not set up", expired=False)
    response = requests.request(
        "POST",
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": settings.box_client_id,
            "client_secret": settings.box_client_secret,
        },
        timeout=_TIMEOUT,
        allow_redirects=False,
    )
    data = _body(response)
    if response.status_code == 200 and data.get("access_token") and data.get("refresh_token"):
        return data
    if data.get("error") in ("invalid_client", "unauthorized_client"):
        raise BoxSignInError("Authentication failed: Box refused the app of this installation", expired=False)
    if response.status_code in (400, 401):
        return None
    raise BoxError(f"Box could not renew the sign-in ({response.status_code})", response=response)


def access_token(integration_id: int, *, rejected: str | None = None, db: Session | None = None) -> str:
    """Return a valid access token for the grant of *integration_id* and store what Box hands out with it.

    Args:
        integration_id: The Box integration that holds the grant.
        rejected: An access token Box no longer accepts although it has not run out.
        db: Session to use. It is committed. Without one, a session of its own is used.
    """
    from app.database import SessionLocal
    from app.utils.encryption import encrypt_value

    session = db or SessionLocal()
    refused = ""
    try:
        for attempt in range(3):
            row, grant = _load_locked(session, integration_id)
            usable = _expires_at(grant) > datetime.now(timezone.utc) + timedelta(seconds=_SPARE_SECONDS)
            if usable and grant.get("access_token") and grant["access_token"] != rejected:
                session.commit()
                return str(grant["access_token"])
            refresh_token = str(grant["refresh_token"])
            answer = _ask_for_tokens(refresh_token) if refresh_token != refused else None
            if answer is not None:
                fresh = grant_from_answer(answer)
                row.credentials = encrypt_value(json.dumps(fresh))  # type: ignore[assignment]
                session.commit()
                return str(fresh["access_token"])
            # SQLite has no row locks: somebody else may have used this refresh token a moment ago. Look again.
            session.rollback()
            refused = refresh_token
            if attempt < 2:
                time.sleep(1)
        raise BoxSignInError("The sign-in to Box has expired or was withdrawn (invalid_grant). Connect Box again.")
    except Exception:
        session.rollback()
        raise
    finally:
        if db is None:
            session.close()


def renew_idle_sign_ins() -> dict[str, int]:
    """Renew every Box sign-in that was not used for a while, before it ends. One failure never stops the others."""
    from app.database import SessionLocal
    from app.utils.encryption import decrypt_value

    result = {"renewed": 0, "failed": 0}
    if not box_configured():
        return result
    with SessionLocal() as db:
        rows = (
            db.query(UserIntegration.id, UserIntegration.credentials)
            .filter(UserIntegration.integration_type == IntegrationType.BOX, UserIntegration.credentials.is_not(None))
            .all()
        )
    for integration_id, credentials in rows:
        try:
            if (
                _expires_at(json.loads(decrypt_value(credentials) or "{}"))
                > datetime.now(timezone.utc) - RENEW_IDLE_AFTER
            ):
                continue
            access_token(int(integration_id))
            result["renewed"] += 1
        except Exception as exc:  # noqa: BLE001
            result["failed"] += 1
            logger.warning("Could not renew the Box sign-in of integration %s: %s", integration_id, type(exc).__name__)
    return result


# ---------------------------------------------------------------------------
# Folders and files
# ---------------------------------------------------------------------------


def _body(response: requests.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _conflict_id(data: dict[str, Any], kind: str) -> str | None:
    """Return the id of the item that already has the name. Box sends one object for files and a list for folders."""
    conflicts = (data.get("context_info") or {}).get("conflicts")
    for item in conflicts if isinstance(conflicts, list) else [conflicts]:
        if isinstance(item, dict) and item.get("type") == kind and item.get("id"):
            return str(item["id"])
    return None


def path_parts(path: str | None) -> list[str]:
    """Split a folder path. Dot segments are refused."""
    parts = [part.strip() for part in str(path or "").replace("\\", "/").split("/") if part.strip()]
    if any(part in (".", "..") for part in parts):
        raise ValueError("Invalid Box folder path")
    return parts


class BoxClient:
    """The Box account behind one integration. Folders are named by Box's own ids; ``"0"`` is the top."""

    def __init__(self, credentials: dict[str, Any], db: Session | None = None) -> None:
        integration_id = credentials.get(_ROW_KEY)
        if not integration_id:
            raise BoxSignInError("Authentication failed: Box is not connected")
        self._id = int(integration_id)
        self._db = db
        self._token = access_token(self._id, db=db)

    def _send(
        self, method: str, url: str, *, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> requests.Response:
        """Send one request. A token that was withdrawn early is renewed once."""
        timeout = kwargs.pop("timeout", _TIMEOUT)
        for renewed in (False, True):
            if renewed:
                self._token = access_token(self._id, rejected=self._token, db=self._db)
            response = requests.request(
                method,
                url,
                headers={**(headers or {}), "Authorization": f"Bearer {self._token}"},
                timeout=timeout,
                allow_redirects=False,
                **kwargs,
            )
            if response.status_code != 401:
                break
        return response

    @staticmethod
    def _refused(response: requests.Response, action: str) -> BoxError:
        """Turn an answer into an error that says whether only this file or the whole account is affected."""
        code = str(_body(response).get("code") or "")
        message = f"Box refused to {action}: {code or response.status_code}"
        # A full account and a file that is too large both come as 403; only a missing right pauses the destination.
        about_the_file = code in ("storage_limit_exceeded", "file_size_limit_exceeded")
        return BoxError(message, code=code, response=None if about_the_file else response)

    def folders(self, folder_id: str = "0") -> tuple[list[tuple[str, str]], bool]:
        """Return ``(id, name)`` of the folders in *folder_id* and whether the list was cut."""
        params = {"fields": "id,type,name", "limit": "1000", "usemarker": "true"}
        found: list[tuple[str, str]] = []
        for _ in range(_MAX_PAGES):
            response = self._send("GET", f"{_API}/folders/{folder_id}/items", params=params)
            if response.status_code != 200:
                raise self._refused(response, "list a folder")
            data = _body(response)
            found += [(str(i["id"]), str(i["name"])) for i in data.get("entries", []) if i.get("type") == "folder"]
            if not data.get("next_marker"):
                return found, False
            params["marker"] = str(data["next_marker"])
        return found, True

    def find(self, path: str | None) -> list[tuple[str, str]] | None:
        """Return id and name of every folder on the way to *path*, or None when it does not exist."""
        trail: list[tuple[str, str]] = []
        for part in path_parts(path):
            children, _ = self.folders(trail[-1][0] if trail else "0")
            # Box does not allow two names that differ only in upper and lower case.
            match = next((child for child in children if child[1].casefold() == part.casefold()), None)
            if match is None:
                return None
            trail.append(match)
        return trail

    def create_folder(self, parent_id: str, name: str) -> tuple[str, str | None]:
        """Create a folder. Returns ``(id, None)``, or ``("", id of the folder that has this name)``."""
        response = self._send("POST", f"{_API}/folders", json={"name": name, "parent": {"id": parent_id}})
        data = _body(response)
        if response.status_code == 201:
            return str(data["id"]), None
        existing = _conflict_id(data, "folder") if response.status_code == 409 else None
        if existing:
            return "", existing
        raise self._refused(response, "create a folder")

    def ensure_folder(self, path: str | None) -> str:
        """Return the id of the folder *path* and create what is missing. Safe when two workers do it at once."""
        folder_id = "0"
        for part in path_parts(path):
            created, existing = self.create_folder(folder_id, part)
            folder_id = created or str(existing)
        return folder_id

    def upload(self, folder_id: str, file_path: str) -> str:
        """Store the file in *folder_id* and return its id. A file of that name gets a new version."""
        name, size = os.path.basename(file_path), os.path.getsize(file_path)
        send = self._upload_in_parts if size >= CHUNKED_FROM else self._upload_at_once
        response = send(file_path, name, size, folder_id, None)
        if response.status_code == 409:
            existing = _conflict_id(_body(response), "file")
            if existing:
                response = send(file_path, name, size, folder_id, existing)
        if response.status_code not in (200, 201):
            raise self._refused(response, "store the file")
        entries = _body(response).get("entries") or []
        if not entries:
            raise BoxError("Box did not confirm the upload")
        return str(entries[0]["id"])

    def _upload_at_once(
        self, file_path: str, name: str, size: int, folder_id: str, existing: str | None
    ) -> requests.Response:
        with open(file_path, "rb") as stream:
            content = stream.read()
        # Box needs the attributes before the file.
        parts = {
            "attributes": (None, json.dumps({"name": name, "parent": {"id": folder_id}}), "application/json"),
            "file": (name, content, "application/octet-stream"),
        }
        url = f"{_UPLOAD}/files/{existing}/content" if existing else f"{_UPLOAD}/files/content"
        return self._send("POST", url, files=parts, timeout=_UPLOAD_TIMEOUT)

    def _upload_in_parts(
        self, file_path: str, name: str, size: int, folder_id: str, existing: str | None
    ) -> requests.Response:
        if existing:
            session = self._send("POST", f"{_UPLOAD}/files/{existing}/upload_sessions", json={"file_size": size})
        else:
            body = {"folder_id": folder_id, "file_name": name, "file_size": size}
            session = self._send("POST", f"{_UPLOAD}/files/upload_sessions", json=body)
        if session.status_code == 409 and not existing:
            return session
        if session.status_code != 201:
            raise self._refused(session, "start the upload")
        plan = _body(session)
        url, part_size = f"{_UPLOAD}/files/upload_sessions/{plan['id']}", int(plan["part_size"])
        whole = hashlib.sha1(usedforsecurity=False)  # Box checks uploads with SHA-1.
        parts: list[dict[str, Any]] = []
        offset = 0
        with open(file_path, "rb") as stream:
            while chunk := stream.read(part_size):
                whole.update(chunk)
                digest = base64.b64encode(hashlib.sha1(chunk, usedforsecurity=False).digest()).decode()
                response = self._send(
                    "PUT",
                    url,
                    data=chunk,
                    headers={
                        "Digest": f"sha={digest}",
                        "Content-Range": f"bytes {offset}-{offset + len(chunk) - 1}/{size}",
                        "Content-Type": "application/octet-stream",
                    },
                    timeout=_UPLOAD_TIMEOUT,
                )
                if response.status_code != 200:
                    raise self._refused(response, "store a part of the file")
                parts.append(_body(response)["part"])
                offset += len(chunk)
        digest = base64.b64encode(whole.digest()).decode()
        for _ in range(_COMMIT_TRIES):
            response = self._send("POST", f"{url}/commit", json={"parts": parts}, headers={"Digest": f"sha={digest}"})
            if response.status_code != 202:
                return response
            # Box is still putting the parts together.
            time.sleep(min(int(response.headers.get("Retry-After") or 2), 10))
        raise BoxError("Box did not finish the upload in time")
