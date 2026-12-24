"""Store documents in a container of an Azure storage account.

Only the name of the account is configurable, never a host, so a destination cannot be pointed at another server.
"""

from __future__ import annotations

import base64
import binascii
import logging
import mimetypes
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs

logger = logging.getLogger(__name__)

_ACCOUNT_RE = re.compile(r"[a-z0-9]{3,24}")
_CONTAINER_RE = re.compile(r"(?=.{3,63}\Z)[a-z0-9]+(?:-[a-z0-9]+)*")
_SAS_RE = re.compile(r"(?:^|[?&])sig=")


class AzureStorageError(RuntimeError):
    """Azure refused a request or the settings cannot work. ``code`` names the message ``azure_storage.error_…``."""

    def __init__(self, code: str, message: str, *, response: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.response = response


def check_names(config: dict[str, Any] | None) -> tuple[str, str]:
    """Return account and container, or raise when one of them cannot exist at Azure."""
    cfg = config or {}
    account, container = str(cfg.get("account_name") or "").strip(), str(cfg.get("container") or "").strip()
    if not _ACCOUNT_RE.fullmatch(account):
        raise AzureStorageError("account", "The name of the Azure storage account is not valid")
    if not _CONTAINER_RE.fullmatch(container):
        raise AzureStorageError("container", "The name of the Azure container is not valid")
    return account, container


def _connection_string_value(text: str, key: str) -> str | None:
    match = re.search(rf"(?:^|;)\s*{key}=([^;]+)", text)
    return match.group(1).strip() if match else None


def parse_access(value: Any) -> tuple[str, str]:
    """Return ``("sas", token)`` or ``("key", key)`` for what the Azure portal offers to copy.

    That is an access key, a connection string, a shared access signature or the full address that contains one.
    """
    text = str(value or "").strip()
    text = (
        _connection_string_value(text, "AccountKey") or _connection_string_value(text, "SharedAccessSignature") or text
    )
    if _SAS_RE.search(text):
        return "sas", text.split("?", 1)[-1]
    try:
        if text and base64.b64decode(text, validate=True):
            return "key", text
    except (binascii.Error, ValueError):
        pass
    raise AzureStorageError("access", "The access key or shared access signature for Azure Storage is not valid")


def _check_signature(token: str) -> None:
    """Say early what Azure would only answer with a general refusal: the signature has ended or may not write."""
    fields = {key: values[0] for key, values in parse_qs(token).items()}
    if "sp" in fields and "w" not in fields["sp"]:
        raise AzureStorageError("no_write", "The shared access signature does not allow writing")
    try:
        end = datetime.fromisoformat(fields["se"].replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return
    if (end if end.tzinfo else end.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
        # The words "authentication failed" pause the destination: every document would stop here.
        raise AzureStorageError("sas_expired", "Authentication failed: the shared access signature has expired")


def container_client(config: dict[str, Any] | None, credentials: dict[str, Any] | None) -> Any:
    """Return a client for the configured container."""
    from azure.core.credentials import AzureNamedKeyCredential, AzureSasCredential
    from azure.storage.blob import ContainerClient

    account, container = check_names(config)
    kind, secret = parse_access((credentials or {}).get("access_key"))
    if kind == "sas":
        _check_signature(secret)
    return ContainerClient(
        account_url=f"https://{account}.blob.core.windows.net",
        container_name=container,
        credential=AzureSasCredential(secret) if kind == "sas" else AzureNamedKeyCredential(account, secret),
        connection_timeout=20,
        read_timeout=120,
        retry_total=2,
    )


def prefix_of(config: dict[str, Any] | None) -> str:
    """Return the folder inside the container, ``""`` or ``"a/b/"``."""
    folder = "/".join(part for part in str((config or {}).get("folder_prefix") or "").split("/") if part.strip())
    return f"{folder}/" if folder else ""


def _refused(exc: Exception) -> AzureStorageError:
    """Keep Azure's short error code. Its full text is long and quotes parts of the signed request."""
    from azure.core.exceptions import HttpResponseError, ServiceRequestError, ServiceResponseError

    if isinstance(exc, HttpResponseError):
        code = str(getattr(exc.error_code, "value", exc.error_code) or "") if hasattr(exc, "error_code") else ""
        kind = {
            "ContainerNotFound": "no_container",
            "AuthorizationPermissionMismatch": "no_right",
        }.get(code, "refused" if exc.status_code in (401, 403) else "failed")
        return AzureStorageError(
            kind, f"Azure Storage refused the request: {code or exc.status_code}", response=exc.response
        )
    if isinstance(exc, (ServiceRequestError, ServiceResponseError)):
        # Worded like other network errors, so that the destination waits instead of failing document by document.
        return AzureStorageError("unreachable", "Azure Storage: failed to establish a new connection")
    return AzureStorageError("failed", f"Azure Storage failed: {type(exc).__name__}")


def upload_file(file_path: str, config: dict[str, Any], credentials: dict[str, Any]) -> str:
    """Store the file and return its name in the container. A file of that name is replaced."""
    from azure.core.exceptions import AzureError
    from azure.storage.blob import ContentSettings

    name = f"{prefix_of(config)}{os.path.basename(file_path)}"
    content_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    with container_client(config, credentials) as client, open(file_path, "rb") as stream:
        try:
            client.upload_blob(
                name,
                stream,
                length=os.path.getsize(file_path),
                overwrite=True,
                content_settings=ContentSettings(content_type=content_type),
            )
        except AzureError as exc:
            raise _refused(exc) from exc
    return name


def folder_names(config: dict[str, Any], credentials: dict[str, Any], limit: int = 500) -> list[str]:
    """Return the names of the folders directly below the configured one."""
    from azure.core.exceptions import AzureError
    from azure.storage.blob import BlobPrefix

    prefix = prefix_of(config)
    names: list[str] = []
    with container_client(config, credentials) as client:
        try:
            for item in client.walk_blobs(name_starts_with=prefix or None, delimiter="/"):
                if isinstance(item, BlobPrefix):
                    names.append(item.name[len(prefix) :].strip("/"))
                if len(names) >= limit:
                    break
        except AzureError as exc:
            raise _refused(exc) from exc
    return names


def check_connection(config: dict[str, Any] | None, credentials: dict[str, Any] | None) -> str:
    """Ask Azure whether the access works, without writing anything. Returns ``ok`` or ``ok_no_list``.

    A signature that may only write cannot be tried without writing; Azure then answers that it is genuine but may
    not list, which is all that can be known.
    """
    from azure.core.exceptions import AzureError

    with container_client(config, credentials) as client:
        try:
            next(iter(client.list_blob_names(results_per_page=1)), None)
        except AzureError as exc:
            problem = _refused(exc)
            if problem.code == "no_right":
                return "ok_no_list"
            raise problem from exc
    return "ok"
